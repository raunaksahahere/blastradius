//! The event loop. Actor 0 is the migration; actor `i + 1` is request `i`.

use std::cmp::Reverse;
use std::collections::{BTreeSet, BinaryHeap, HashMap, VecDeque};

use crate::locks::{ActorId, LockMode, LockTable};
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
    /// The `u32` is the wait it belongs to; later waits ignore it.
    LockTimeout(ActorId, u32),
    DeadlockCheck(ActorId, u32),
}

#[derive(Debug, Clone, Copy)]
struct Wait {
    relation: usize,
    mode: LockMode,
    since: Micros,
}

#[derive(Debug, Default)]
struct Actor {
    /// Locks of the current step acquired so far.
    acquired: usize,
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
                Event::LockTimeout(actor, wait) => {
                    if self.still_in(actor, wait) {
                        self.abort(actor, Outcome::LockTimeout);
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
        while let Some((relation, mode)) = self.next_lock(actor) {
            self.actors[actor].touched.push(relation);
            if !self.table.acquire(actor, relation, mode) {
                self.start_waiting(actor, relation, mode);
                return;
            }
            self.actors[actor].acquired += 1;
        }
        let duration = if actor == MIGRATION {
            self.step().source.duration_ms
        } else {
            self.arrivals[actor - 1].duration_ms
        };
        self.push(self.now + micros(duration), Event::StepDone(actor));
    }

    fn start_waiting(&mut self, actor: ActorId, relation: usize, mode: LockMode) {
        let a = &mut self.actors[actor];
        a.wait_number += 1;
        a.waiting = Some(Wait {
            relation,
            mode,
            since: self.now,
        });
        let number = a.wait_number;
        self.push(
            self.now + micros(self.scenario.deadlock_timeout_ms),
            Event::DeadlockCheck(actor, number),
        );
        if actor == MIGRATION {
            let names: BTreeSet<&str> = self
                .table
                .blockers(actor, relation, mode)
                .into_iter()
                .map(|b| self.name_of(b))
                .collect();
            self.waits.push(MigrationWait {
                step: self.step().source.label.clone(),
                relation: self.relations[relation].to_owned(),
                mode,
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
        self.actors[actor].acquired = 0;
        self.cursor.1 += 1;
        if self.cursor.1 < self.migration[self.cursor.0].len() {
            return self.advance(actor);
        }
        self.cursor = (self.cursor.0 + 1, 0);
        if self.cursor.0 < self.migration.len() {
            self.release_locks(actor);
            self.advance(actor);
        } else {
            self.finish(actor, true);
        }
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

    /// Whether the actor is, through locks actually held, waiting on itself.
    fn in_deadlock(&self, start: ActorId) -> bool {
        let mut seen = BTreeSet::new();
        let mut stack = vec![start];
        while let Some(actor) = stack.pop() {
            let Some(wait) = self.actors[actor].waiting else {
                continue;
            };
            for blocker in self.table.blockers(actor, wait.relation, wait.mode) {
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

/// Simulates seeds `first_seed..first_seed + runs`.
pub fn monte_carlo(
    scenario: &Scenario,
    first_seed: u64,
    runs: usize,
) -> Result<MonteCarloReport, String> {
    scenario.validate()?;
    let reports = (0..runs as u64).map(|i| run(scenario, first_seed.wrapping_add(i)));
    let (mut stall, mut impacted, mut failed) = (Vec::new(), Vec::new(), Vec::new());
    let mut migration_failures = 0;
    let mut worst: Option<SimulationReport> = None;
    for r in reports {
        stall.push(r.summary.stall_ms);
        impacted.push(r.summary.impacted as f64);
        failed.push(r.summary.failed as f64);
        migration_failures += usize::from(r.migration.outcome != Outcome::Completed);
        if worst
            .as_ref()
            .is_none_or(|w| r.summary.stall_ms > w.summary.stall_ms)
        {
            worst = Some(r);
        }
    }
    let worst = worst.ok_or("runs must be at least 1")?;
    let baseline = Scenario {
        migration: Vec::new(),
        ..scenario.clone()
    };
    Ok(MonteCarloReport {
        runs,
        stall_ms: percentiles(stall),
        impacted: percentiles(impacted),
        failed: percentiles(failed),
        migration_failures,
        baseline_impacted: run(&baseline, worst.seed).summary.impacted,
        worst,
    })
}
