//! The event loop. Actor 0 is the migration; actor `i + 1` is request `i`.

use std::cmp::Reverse;
use std::collections::{BTreeSet, BinaryHeap, HashMap, VecDeque};

use crate::locks::{Acquire, ActorId, LockMode, LockTable};
use crate::metrics::{percentiles, summarize};
use crate::model::*;
use crate::schedule::schedule;

const MIGRATION: ActorId = 0;

/// Integer microseconds, so event order never depends on float rounding.
type Micros = i64;

fn micros(ms: f64) -> Micros {
    (ms * 1000.0).round() as Micros
}

fn millis(us: Micros) -> f64 {
    us as f64 / 1000.0
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Event {
    Arrive(ActorId),
    StartMigration,
    StepDone(ActorId),
    /// A finished request gives its connection back.
    ReturnConnection(ActorId),
    /// The `u32` is the wait it belongs to; later waits ignore it.
    LockTimeout(ActorId, u32),
    DeadlockCheck(ActorId, u32),
}

#[derive(Debug)]
enum Obstacle {
    Lock(usize, LockMode),
    Transactions(BTreeSet<ActorId>),
}

#[derive(Debug)]
struct Wait {
    obstacle: Obstacle,
    since: Micros,
}

#[derive(Debug, Default)]
struct Actor {
    /// Locks of the current step acquired so far.
    acquired: usize,
    /// Whether the current step has finished waiting for other transactions.
    waited_for_others: bool,
    touched: Vec<usize>,
    waiting: Option<Wait>,
    wait_number: u32,
    finished: Option<(Micros, bool)>,
}

struct CompiledStep<'a> {
    source: &'a Step,
    locks: Vec<(usize, LockMode)>,
}

struct Pool {
    free: u32,
    queue: VecDeque<ActorId>,
    exhausted: Micros,
    queued_since: Micros,
}

struct Engine<'a> {
    scenario: &'a Scenario,
    arrivals: &'a [Arrival],
    relations: Vec<&'a str>,
    class_locks: Vec<Vec<(usize, LockMode)>>,
    class_pool: Vec<usize>,
    migration: Vec<Vec<CompiledStep<'a>>>,
    /// Current (transaction, step) of the migration.
    cursor: (usize, usize),
    outcome: Outcome,
    retries: u32,
    /// Retries used by the current transaction.
    attempt: u32,
    /// Requests that have a connection and have not finished.
    running: BTreeSet<ActorId>,
    waits: Vec<MigrationWait>,
    now: Micros,
    events: BinaryHeap<Reverse<(Micros, u64, Event)>>,
    sequence: u64,
    actors: Vec<Actor>,
    table: LockTable,
    pools: Vec<Pool>,
}

impl<'a> Engine<'a> {
    fn new(scenario: &'a Scenario, arrivals: &'a [Arrival]) -> Self {
        let mut relations = Vec::new();
        let mut ids: HashMap<&'a str, usize> = HashMap::new();
        let mut compile = |locks: &'a [LockRequest]| -> Vec<(usize, LockMode)> {
            locks
                .iter()
                .map(|l| {
                    let id = *ids.entry(l.relation.as_str()).or_insert_with(|| {
                        relations.push(l.relation.as_str());
                        relations.len() - 1
                    });
                    (id, l.mode)
                })
                .collect()
        };
        let class_locks = scenario.classes.iter().map(|c| compile(&c.locks)).collect();
        let migration = scenario
            .migration
            .iter()
            .filter(|t| !t.steps.is_empty())
            .map(|t| {
                t.steps
                    .iter()
                    .map(|source| CompiledStep {
                        source,
                        locks: compile(&source.locks),
                    })
                    .collect()
            })
            .collect();
        let pool_names: Vec<&String> = scenario.pools.keys().collect();
        let mut engine = Engine {
            scenario,
            arrivals,
            table: LockTable::new(relations.len()),
            relations,
            class_locks,
            class_pool: scenario
                .classes
                .iter()
                .map(|c| {
                    pool_names
                        .iter()
                        .position(|&n| *n == c.pool)
                        .expect("validated")
                })
                .collect(),
            migration,
            cursor: (0, 0),
            outcome: Outcome::Completed,
            retries: 0,
            attempt: 0,
            running: BTreeSet::new(),
            waits: Vec::new(),
            now: 0,
            events: BinaryHeap::with_capacity(arrivals.len() + 16),
            sequence: 0,
            actors: (0..=arrivals.len()).map(|_| Actor::default()).collect(),
            pools: scenario
                .pools
                .values()
                .map(|&free| Pool {
                    free,
                    queue: VecDeque::new(),
                    exhausted: 0,
                    queued_since: 0,
                })
                .collect(),
        };
        for (i, a) in arrivals.iter().enumerate() {
            engine.push(micros(a.at_ms), Event::Arrive(i + 1));
        }
        if !engine.migration.is_empty() {
            engine.push(0, Event::StartMigration);
        }
        engine
    }

    fn push(&mut self, at: Micros, event: Event) {
        self.sequence += 1;
        self.events.push(Reverse((at, self.sequence, event)));
    }

    fn run(&mut self) {
        while let Some(Reverse((at, _, event))) = self.events.pop() {
            self.now = at;
            match event {
                Event::Arrive(actor) => self.arrive(actor),
                Event::StartMigration => self.advance(MIGRATION),
                Event::StepDone(actor) => self.step_done(actor),
                Event::ReturnConnection(actor) => self.return_connection(actor),
                Event::LockTimeout(actor, wait) => {
                    if self.still_in(actor, wait) {
                        self.lock_timeout(actor);
                    }
                }
                Event::DeadlockCheck(actor, wait) => {
                    if self.still_in(actor, wait) && self.in_deadlock(actor) {
                        self.abort(actor, Outcome::Deadlock);
                    }
                }
            }
        }
    }

    fn still_in(&self, actor: ActorId, wait: u32) -> bool {
        self.actors[actor].waiting.is_some() && self.actors[actor].wait_number == wait
    }

    fn class_of(&self, actor: ActorId) -> usize {
        self.arrivals[actor - 1].class
    }

    fn name_of(&self, actor: ActorId) -> &'a str {
        if actor == MIGRATION {
            "migration"
        } else {
            &self.scenario.classes[self.class_of(actor)].name
        }
    }

    fn step(&self) -> &CompiledStep<'a> {
        &self.migration[self.cursor.0][self.cursor.1]
    }

    fn next_lock(&self, actor: ActorId) -> Option<(usize, LockMode)> {
        let locks = if actor == MIGRATION {
            &self.step().locks
        } else {
            &self.class_locks[self.class_of(actor)]
        };
        locks.get(self.actors[actor].acquired).copied()
    }

    fn arrive(&mut self, actor: ActorId) {
        let pool = &mut self.pools[self.class_pool[self.arrivals[actor - 1].class]];
        if pool.free > 0 {
            pool.free -= 1;
            self.advance(actor);
        } else {
            if pool.queue.is_empty() {
                pool.queued_since = self.now;
            }
            pool.queue.push_back(actor);
        }
    }

    /// Takes the remaining locks of the current step, then runs it.
    fn advance(&mut self, actor: ActorId) {
        if actor != MIGRATION {
            self.running.insert(actor);
        }
        while let Some((relation, mode)) = self.next_lock(actor) {
            self.actors[actor].touched.push(relation);
            match self.table.acquire(actor, relation, mode) {
                Acquire::Granted => self.actors[actor].acquired += 1,
                Acquire::Queued => {
                    return self.start_waiting(actor, Obstacle::Lock(relation, mode));
                }
                Acquire::Deadlock => return self.abort(actor, Outcome::Deadlock),
            }
        }
        if actor == MIGRATION && !self.actors[actor].waited_for_others {
            self.actors[actor].waited_for_others = true;
            let others = self.transactions_to_wait_for();
            if !others.is_empty() {
                return self.start_waiting(actor, Obstacle::Transactions(others));
            }
        }
        let duration = if actor == MIGRATION {
            self.step().source.duration_ms
        } else {
            self.arrivals[actor - 1].duration_ms
        };
        self.push(self.now + micros(duration), Event::StepDone(actor));
    }

    fn transactions_to_wait_for(&self) -> BTreeSet<ActorId> {
        match self.step().source.wait_for {
            None => BTreeSet::new(),
            Some(WaitFor::Transactions) => self.running.clone(),
            Some(WaitFor::Lockers(mode)) => self
                .step()
                .locks
                .iter()
                .flat_map(|&(relation, _)| self.table.blockers(MIGRATION, relation, mode))
                .collect(),
        }
    }

    /// Everyone the actor is directly waiting for, through locks actually held.
    fn blockers(&self, actor: ActorId) -> Vec<ActorId> {
        match self.actors[actor].waiting.as_ref().map(|w| &w.obstacle) {
            None => Vec::new(),
            Some(&Obstacle::Lock(relation, mode)) => self.table.blockers(actor, relation, mode),
            Some(Obstacle::Transactions(others)) => others.iter().copied().collect(),
        }
    }

    fn start_waiting(&mut self, actor: ActorId, obstacle: Obstacle) {
        let lock = match obstacle {
            Obstacle::Lock(relation, mode) => Some(LockRequest {
                relation: self.relations[relation].to_owned(),
                mode,
            }),
            Obstacle::Transactions(_) => None,
        };
        let a = &mut self.actors[actor];
        a.wait_number += 1;
        a.waiting = Some(Wait {
            obstacle,
            since: self.now,
        });
        let number = a.wait_number;
        self.push(
            self.now + micros(self.scenario.deadlock_timeout_ms),
            Event::DeadlockCheck(actor, number),
        );
        if actor == MIGRATION {
            let names: BTreeSet<&str> = self
                .blockers(actor)
                .into_iter()
                .map(|b| self.name_of(b))
                .collect();
            self.waits.push(MigrationWait {
                step: self.step().source.label.clone(),
                lock,
                waited_ms: 0.0,
                blockers: names.into_iter().map(str::to_owned).collect(),
            });
            if let Some(timeout) = self.step().source.lock_timeout_ms {
                self.push(
                    self.now + micros(timeout),
                    Event::LockTimeout(actor, number),
                );
            }
        }
    }

    fn end_wait(&mut self, actor: ActorId) {
        let wait = self.actors[actor].waiting.take();
        if let (MIGRATION, Some(wait), Some(record)) = (actor, wait, self.waits.last_mut()) {
            record.waited_ms = millis(self.now - wait.since);
        }
    }

    fn step_done(&mut self, actor: ActorId) {
        if actor != MIGRATION {
            return self.finish(actor, true);
        }
        self.reset_step();
        self.cursor.1 += 1;
        if self.cursor.1 < self.migration[self.cursor.0].len() {
            return self.advance(actor);
        }
        self.cursor = (self.cursor.0 + 1, 0);
        self.attempt = 0;
        if self.cursor.0 < self.migration.len() {
            self.release_locks(actor);
            self.advance(actor);
        } else {
            self.finish(actor, true);
        }
    }

    fn reset_step(&mut self) {
        let migration = &mut self.actors[MIGRATION];
        migration.acquired = 0;
        migration.waited_for_others = false;
    }

    fn lock_timeout(&mut self, actor: ActorId) {
        let retries = self.scenario.retry.as_ref().map_or(0, |r| r.attempts);
        let transaction = &self.migration[self.cursor.0];
        // A failed CONCURRENTLY command leaves an invalid index behind, so
        // repeating it as is would not work.
        let repeatable = transaction.iter().all(|s| s.source.wait_for.is_none());
        if !repeatable || self.attempt >= retries {
            return self.abort(actor, Outcome::LockTimeout);
        }
        self.end_wait(actor);
        self.attempt += 1;
        self.retries += 1;
        self.cursor.1 = 0;
        self.reset_step();
        self.release_locks(actor);
        let delay = self.scenario.retry.as_ref().map_or(0.0, |r| r.delay_ms);
        self.push(self.now + micros(delay), Event::StartMigration);
    }

    fn abort(&mut self, actor: ActorId, outcome: Outcome) {
        self.end_wait(actor);
        if actor == MIGRATION {
            self.outcome = outcome;
        }
        self.finish(actor, false);
    }

    fn finish(&mut self, actor: ActorId, ok: bool) {
        self.actors[actor].finished = Some((self.now, ok));
        self.release_locks(actor);
        if actor == MIGRATION {
            return;
        }
        self.running.remove(&actor);
        if let Some(Wait {
            obstacle: Obstacle::Transactions(others),
            ..
        }) = &mut self.actors[MIGRATION].waiting
            && others.remove(&actor)
            && others.is_empty()
        {
            self.end_wait(MIGRATION);
            self.advance(MIGRATION);
        }
        match micros(self.scenario.connection_overhead_ms) {
            0 => self.return_connection(actor),
            overhead => self.push(self.now + overhead, Event::ReturnConnection(actor)),
        }
    }

    fn return_connection(&mut self, actor: ActorId) {
        let pool = &mut self.pools[self.class_pool[self.arrivals[actor - 1].class]];
        match pool.queue.pop_front() {
            Some(next) => {
                if pool.queue.is_empty() {
                    pool.exhausted += self.now - pool.queued_since;
                }
                self.advance(next);
            }
            None => pool.free += 1,
        }
    }

    fn release_locks(&mut self, actor: ActorId) {
        let mut touched = std::mem::take(&mut self.actors[actor].touched);
        touched.sort_unstable();
        touched.dedup();
        for relation in touched {
            for woken in self.table.release(actor, relation) {
                self.end_wait(woken);
                self.actors[woken].acquired += 1;
                self.advance(woken);
            }
        }
    }

    fn in_deadlock(&self, start: ActorId) -> bool {
        let mut seen = BTreeSet::new();
        let mut stack = vec![start];
        while let Some(actor) = stack.pop() {
            for blocker in self.blockers(actor) {
                if blocker == start {
                    return true;
                }
                if seen.insert(blocker) {
                    stack.push(blocker);
                }
            }
        }
        false
    }

    fn report(self, seed: u64) -> SimulationReport {
        let records: Vec<Record> = self
            .arrivals
            .iter()
            .zip(&self.actors[1..])
            .map(|(a, actor)| {
                let (finish, ok) = actor
                    .finished
                    .expect("every request finishes or is aborted");
                Record {
                    class: a.class,
                    arrival_ms: a.at_ms,
                    finish_ms: millis(finish),
                    nominal_ms: a.duration_ms,
                    ok,
                }
            })
            .collect();
        let summary = summarize(&records, self.scenario.classes.len(), self.scenario.slo_ms);
        SimulationReport {
            seed,
            truncated: summary.impacted > 0 && summary.stall_end_ms >= self.scenario.horizon_ms,
            summary,
            migration: MigrationReport {
                outcome: self.outcome,
                duration_ms: self.actors[MIGRATION]
                    .finished
                    .map_or(0.0, |(at, _)| millis(at)),
                retries: self.retries,
                waits: self.waits,
            },
            pool_exhausted_ms: self
                .scenario
                .pools
                .keys()
                .cloned()
                .zip(self.pools.iter().map(|p| millis(p.exhausted)))
                .collect(),
        }
    }
}

fn run(scenario: &Scenario, seed: u64) -> SimulationReport {
    let arrivals = schedule(scenario, seed);
    let mut engine = Engine::new(scenario, &arrivals);
    engine.run();
    engine.report(seed)
}

pub fn simulate(scenario: &Scenario, seed: u64) -> Result<SimulationReport, String> {
    scenario.validate()?;
    Ok(run(scenario, seed))
}

struct SeedOutcome {
    seed: u64,
    stall_ms: f64,
    max_delay_ms: f64,
    impacted: f64,
    failed: f64,
    migration_ms: f64,
    completed: bool,
}

impl SeedOutcome {
    fn of(report: &SimulationReport) -> Self {
        Self {
            seed: report.seed,
            stall_ms: report.summary.stall_ms,
            max_delay_ms: report.summary.max_delay_ms,
            impacted: report.summary.impacted as f64,
            failed: report.summary.failed as f64,
            migration_ms: report.migration.duration_ms,
            completed: report.migration.outcome == Outcome::Completed,
        }
    }
}

/// Simulates seeds `first_seed..first_seed + runs`.
pub fn monte_carlo(
    scenario: &Scenario,
    first_seed: u64,
    runs: usize,
) -> Result<MonteCarloReport, String> {
    scenario.validate()?;
    let seeds: Vec<u64> = (0..runs as u64)
        .map(|i| first_seed.wrapping_add(i))
        .collect();
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    let outcomes: Vec<SeedOutcome> = std::thread::scope(|scope| {
        let workers: Vec<_> = seeds
            .chunks(runs.div_ceil(threads).max(1))
            .map(|chunk| {
                scope.spawn(move || {
                    chunk
                        .iter()
                        .map(|&seed| SeedOutcome::of(&run(scenario, seed)))
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        workers
            .into_iter()
            .flat_map(|w| w.join().expect("simulation panicked"))
            .collect()
    });
    // The first of equals, so the answer does not depend on the thread count.
    let worst = outcomes
        .iter()
        .rev()
        .max_by(|a, b| a.stall_ms.total_cmp(&b.stall_ms))
        .ok_or("runs must be at least 1")?;
    let worst = run(scenario, worst.seed);
    let column = |f: fn(&SeedOutcome) -> f64| percentiles(outcomes.iter().map(f).collect());
    let baseline = Scenario {
        migration: Vec::new(),
        ..scenario.clone()
    };
    Ok(MonteCarloReport {
        first_seed,
        runs,
        max_delay_ms: column(|o| o.max_delay_ms),
        holds: scenario.holds(),
        stall_ms: column(|o| o.stall_ms),
        impacted: column(|o| o.impacted),
        failed: column(|o| o.failed),
        migration_failures: outcomes.iter().filter(|o| !o.completed).count(),
        migration_ms: column(|o| o.migration_ms),
        baseline_impacted: run(&baseline, worst.seed).summary.impacted,
        worst,
    })
}
