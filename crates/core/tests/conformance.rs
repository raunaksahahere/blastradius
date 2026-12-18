//! Runs random lock traffic through the model and a real PostgreSQL server in
//! lockstep. After every operation both must agree on who holds and who waits
//! for what. Skipped unless `BLASTRADIUS_TEST_DSN` is set.

use std::collections::BTreeSet;
use std::sync::mpsc::{Sender, channel};
use std::thread;
use std::time::{Duration, Instant};

use blastradius_core::locks::{Acquire, LockMode, LockTable};
use postgres::{Client, NoTls};

const SESSIONS: usize = 7;
const TABLES: usize = 2;
const OPERATIONS: usize = 600;

/// (session, table, mode, granted)
type State = BTreeSet<(usize, usize, String, bool)>;

struct Session {
    pid: i32,
    commands: Sender<String>,
}

/// Minimal xorshift; statistical quality is irrelevant here.
struct Rng(u64);

impl Rng {
    fn below(&mut self, n: usize) -> usize {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        (self.0 % n as u64) as usize
    }
}

fn mode_name(mode: LockMode) -> String {
    format!("{mode:?}Lock")
}

/// `ShareRowExclusive` becomes `SHARE ROW EXCLUSIVE`.
fn sql_name(mode: LockMode) -> String {
    let mut sql = String::new();
    for c in format!("{mode:?}").chars() {
        if c.is_uppercase() && !sql.is_empty() {
            sql.push(' ');
        }
        sql.push(c.to_ascii_uppercase());
    }
    sql
}

fn connect_session(dsn: &str) -> Session {
    let mut client = Client::connect(dsn, NoTls).unwrap();
    // Only immediately detected deadlocks: the lock table does not model the timer.
    client.batch_execute("SET deadlock_timeout = '1h'").unwrap();
    let pid = client
        .query_one("SELECT pg_backend_pid()", &[])
        .unwrap()
        .get(0);
    let (commands, inbox) = channel::<String>();
    thread::spawn(move || {
        for sql in inbox {
            // Failures are expected: deadlocks and cancelled waits.
            let _ = client.batch_execute(&sql);
        }
    });
    Session { pid, commands }
}

fn server_state(observer: &mut Client, sessions: &[Session], schema: &str) -> State {
    let pids: Vec<i32> = sessions.iter().map(|s| s.pid).collect();
    observer
        .query(
            "SELECT l.pid, right(c.relname, 1)::int, l.mode, l.granted
             FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
             WHERE l.pid = ANY($1) AND c.relnamespace = $2::text::regnamespace",
            &[&pids, &schema],
        )
        .unwrap()
        .iter()
        .map(|row| {
            let session = pids
                .iter()
                .position(|&p| p == row.get::<_, i32>(0))
                .unwrap();
            (
                session,
                row.get::<_, i32>(1) as usize,
                row.get(2),
                row.get(3),
            )
        })
        .collect()
}

/// Returns how many waits and deadlocks occurred.
fn run(dsn: &str, seed: u64) -> (usize, usize) {
    let schema = format!("conformance_{}_{seed}", std::process::id());
    let mut observer = Client::connect(dsn, NoTls).unwrap();
    observer
        .batch_execute(&format!("CREATE SCHEMA {schema}"))
        .unwrap();
    for t in 0..TABLES {
        observer
            .batch_execute(&format!("CREATE TABLE {schema}.t{t} ()"))
            .unwrap();
    }
    let sessions: Vec<Session> = (0..SESSIONS).map(|_| connect_session(dsn)).collect();

    let mut rng = Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1);
    let mut model = LockTable::new(TABLES);
    let mut expected = State::new();
    let mut waiting: Vec<Option<(usize, LockMode)>> = vec![None; SESSIONS];
    let mut history = Vec::new();
    let (mut waits, mut deadlocks) = (0, 0);

    for s in &sessions {
        s.commands.send("BEGIN".into()).unwrap();
    }
    for _ in 0..OPERATIONS {
        let s = rng.below(SESSIONS);
        let mut end_transaction = false;
        if waiting[s].is_some() {
            // Cancel some waits, but leave most so that queues build up.
            if rng.below(4) != 0 {
                continue;
            }
            history.push(format!("{s}: cancel"));
            observer
                .execute("SELECT pg_cancel_backend($1)", &[&sessions[s].pid])
                .unwrap();
            end_transaction = true;
        } else if rng.below(5) == 0 {
            history.push(format!("{s}: rollback"));
            end_transaction = true;
        } else {
            let (table, mode) = (rng.below(TABLES), LockMode::ALL[rng.below(8)]);
            let result = model.acquire(s, table, mode);
            history.push(format!("{s}: t{table} {mode:?} -> {result:?}"));
            let lock = format!("LOCK TABLE {schema}.t{table} IN {} MODE", sql_name(mode));
            sessions[s].commands.send(lock).unwrap();
            match result {
                Acquire::Granted => {
                    expected.insert((s, table, mode_name(mode), true));
                }
                Acquire::Queued => {
                    waits += 1;
                    waiting[s] = Some((table, mode));
                    expected.insert((s, table, mode_name(mode), false));
                }
                Acquire::Deadlock => {
                    deadlocks += 1;
                    end_transaction = true;
                }
            }
        }
        if end_transaction {
            sessions[s].commands.send("ROLLBACK".into()).unwrap();
            sessions[s].commands.send("BEGIN".into()).unwrap();
            waiting[s] = None;
            expected.retain(|lock| lock.0 != s);
            for table in 0..TABLES {
                for woken in model.release(s, table) {
                    let (t, mode) = waiting[woken].take().expect("only waiters are woken");
                    expected.remove(&(woken, t, mode_name(mode), false));
                    expected.insert((woken, t, mode_name(mode), true));
                }
            }
        }

        let deadline = Instant::now() + Duration::from_secs(3);
        loop {
            let actual = server_state(&mut observer, &sessions, &schema);
            if actual == expected {
                break;
            }
            if Instant::now() > deadline {
                let recent = &history[history.len().saturating_sub(25)..];
                panic!(
                    "seed {seed} diverged after:\n{}\nonly in PostgreSQL: {:?}\nonly in the model: {:?}",
                    recent.join("\n"),
                    actual.difference(&expected).collect::<Vec<_>>(),
                    expected.difference(&actual).collect::<Vec<_>>(),
                );
            }
        }
    }

    for s in &sessions {
        observer
            .execute("SELECT pg_terminate_backend($1)", &[&s.pid])
            .unwrap();
    }
    observer
        .batch_execute(&format!("DROP SCHEMA {schema} CASCADE"))
        .unwrap();
    (waits, deadlocks)
}

#[test]
fn model_agrees_with_postgres_on_random_traffic() {
    let Ok(dsn) = std::env::var("BLASTRADIUS_TEST_DSN") else {
        eprintln!("skipped: BLASTRADIUS_TEST_DSN is not set");
        return;
    };
    let (waits, deadlocks) = thread::scope(|scope| {
        let runs: Vec<_> = (1..=6)
            .map(|seed| {
                let dsn = &dsn;
                scope.spawn(move || run(dsn, seed))
            })
            .collect();
        runs.into_iter()
            .map(|r| r.join().unwrap())
            .fold((0, 0), |a, b| (a.0 + b.0, a.1 + b.1))
    });
    assert!(
        waits > 300,
        "too little contention to mean anything: {waits} waits"
    );
    assert!(deadlocks > 5, "deadlocks hardly exercised: {deadlocks}");
}
