//! Input and output types. Times in the public model are milliseconds relative
//! to the start of the migration, so requests before it have negative times.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::locks::LockMode;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LockRequest {
    pub relation: String,
    pub mode: LockMode,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Distribution {
    #[default]
    Fixed,
    Exponential,
}

/// A kind of request: a query, how often it arrives and how long it runs.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Class {
    pub name: String,
    pub pool: String,
    /// Poisson arrivals.
    #[serde(default)]
    pub rate_per_sec: f64,
    /// Extra arrivals at exact times.
    #[serde(default)]
    pub at_ms: Vec<f64>,
    pub duration_ms: f64,
    #[serde(default)]
    pub distribution: Distribution,
    pub locks: Vec<LockRequest>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Step {
    pub label: String,
    pub locks: Vec<LockRequest>,
    pub duration_ms: f64,
    /// `lock_timeout` in effect, per lock acquisition as in PostgreSQL.
    #[serde(default)]
    pub lock_timeout_ms: Option<f64>,
    /// Other transactions that must end before the step can run.
    #[serde(default)]
    pub wait_for: Option<WaitFor>,
}

/// How `CONCURRENTLY` commands wait. They do so without blocking anyone.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WaitFor {
    /// Transactions holding a lock on the step's relations that conflicts with
    /// this mode.
    Lockers(LockMode),
    /// Every transaction in progress. PostgreSQL only waits for those with a
    /// snapshot, so this is too pessimistic for some that sit idle.
    Transactions,
}

/// What to do when the migration hits `lock_timeout`.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Retry {
    /// Retries of each transaction after its first attempt.
    pub attempts: u32,
    pub delay_ms: f64,
}

/// Locks are held until the end of the transaction.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Transaction {
    pub steps: Vec<Step>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scenario {
    /// Version of this file format.
    pub format: u32,
    pub pools: BTreeMap<String, u32>,
    pub classes: Vec<Class>,
    pub migration: Vec<Transaction>,
    /// Traffic generated before the migration starts.
    pub warmup_ms: f64,
    /// Traffic generated after it starts.
    pub horizon_ms: f64,
    /// A request delayed by more than this counts as impacted.
    pub slo_ms: f64,
    #[serde(default = "default_deadlock_timeout")]
    pub deadlock_timeout_ms: f64,
    #[serde(default)]
    pub retry: Option<Retry>,
    /// How long a connection stays taken after each query has finished: network,
    /// driver and application code. No locks are held meanwhile.
    #[serde(default)]
    pub connection_overhead_ms: f64,
}

/// Increased when old scenario files would be misread.
pub const FORMAT: u32 = 1;

fn default_deadlock_timeout() -> f64 {
    1000.0
}

impl Scenario {
    /// The migration's locks that conflict with the workload.
    pub fn holds(&self) -> Vec<Hold> {
        let mut holds = Vec::new();
        for (t, transaction) in self.migration.iter().enumerate() {
            for (s, step) in transaction.steps.iter().enumerate() {
                let held_ms = transaction.steps[s..].iter().map(|s| s.duration_ms).sum();
                for lock in &step.locks {
                    let conflicts = |other: &LockRequest| {
                        other.relation == lock.relation && other.mode.conflicts_with(lock.mode)
                    };
                    let blocks: Vec<String> = self
                        .classes
                        .iter()
                        .filter(|c| c.locks.iter().any(conflicts))
                        .map(|c| c.name.clone())
                        .collect();
                    if !blocks.is_empty() {
                        holds.push(Hold {
                            transaction: t,
                            step: s,
                            relation: lock.relation.clone(),
                            mode: lock.mode,
                            held_ms,
                            blocks,
                        });
                    }
                }
            }
        }
        holds
    }

    pub fn validate(&self) -> Result<(), String> {
        let duration = |what: &str, v: f64| {
            if v.is_finite() && v >= 0.0 {
                Ok(())
            } else {
                Err(format!("{what} must be a non-negative number, got {v}"))
            }
        };
        if self.format != FORMAT {
            return Err(format!(
                "scenario format {} is not supported, expected {FORMAT}; capture it again",
                self.format
            ));
        }
        if let Some(retry) = &self.retry {
            duration("retry delay_ms", retry.delay_ms)?;
        }
        duration("warmup_ms", self.warmup_ms)?;
        duration("horizon_ms", self.horizon_ms)?;
        duration("slo_ms", self.slo_ms)?;
        duration("connection_overhead_ms", self.connection_overhead_ms)?;
        duration("deadlock_timeout_ms", self.deadlock_timeout_ms)?;
        for (name, &size) in &self.pools {
            if size == 0 {
                return Err(format!("pool '{name}' must have at least one connection"));
            }
        }
        for c in &self.classes {
            if !self.pools.contains_key(&c.pool) {
                return Err(format!("class '{}' uses unknown pool '{}'", c.name, c.pool));
            }
            duration(&format!("class '{}' duration_ms", c.name), c.duration_ms)?;
            duration(&format!("class '{}' rate_per_sec", c.name), c.rate_per_sec)?;
            if c.at_ms.iter().any(|t| !t.is_finite()) {
                return Err(format!("class '{}' has a non-finite at_ms", c.name));
            }
        }
        for s in self.migration.iter().flat_map(|t| &t.steps) {
            duration(&format!("step '{}' duration_ms", s.label), s.duration_ms)?;
            if let Some(t) = s.lock_timeout_ms {
                duration(&format!("step '{}' lock_timeout_ms", s.label), t)?;
            }
        }
        Ok(())
    }
}

/// One planned request. The verifier replays these against a real server.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Arrival {
    pub class: usize,
    pub at_ms: f64,
    pub duration_ms: f64,
}

/// What happened to one request, simulated or measured.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Record {
    pub class: usize,
    pub arrival_ms: f64,
    pub finish_ms: f64,
    /// How long it would have taken with no contention.
    pub nominal_ms: f64,
    pub ok: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct ClassImpact {
    pub class: usize,
    pub total: usize,
    pub impacted: usize,
    pub failed: usize,
    pub max_delay_ms: f64,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Summary {
    pub total: usize,
    /// Delayed past the SLO, or failed.
    pub impacted: usize,
    pub failed: usize,
    /// Time during which at least one impacted request was held up.
    pub stall_ms: f64,
    pub stall_start_ms: f64,
    pub stall_end_ms: f64,
    pub max_delay_ms: f64,
    pub classes: Vec<ClassImpact>,
    /// Overdue requests at evenly spaced instants across `timeline_span_ms`.
    pub timeline: Vec<usize>,
    pub timeline_span_ms: (f64, f64),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Completed,
    LockTimeout,
    Deadlock,
}

/// Something the migration had to wait for.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MigrationWait {
    pub step: String,
    /// The lock it wanted, or `None` if it waited for transactions to end.
    pub lock: Option<LockRequest>,
    pub waited_ms: f64,
    /// Names of the classes in the way when the wait began.
    pub blockers: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MigrationReport {
    pub outcome: Outcome,
    pub duration_ms: f64,
    /// Attempts cut short by `lock_timeout` and tried again.
    pub retries: u32,
    pub waits: Vec<MigrationWait>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SimulationReport {
    pub seed: u64,
    pub summary: Summary,
    pub migration: MigrationReport,
    /// Time each pool spent with requests queued for a connection.
    pub pool_exhausted_ms: BTreeMap<String, f64>,
    /// The stall lasted past the simulated traffic, so it is a lower bound.
    pub truncated: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Percentiles {
    pub p50: f64,
    pub p95: f64,
    pub max: f64,
}

/// A lock the migration takes that conflicts with part of the workload.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Hold {
    /// Indexes into `Scenario::migration` and its steps.
    pub transaction: usize,
    pub step: usize,
    pub relation: String,
    pub mode: LockMode,
    /// From this step to the end of the transaction, without any waiting.
    pub held_ms: f64,
    /// Names of the classes that cannot run meanwhile.
    pub blocks: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MonteCarloReport {
    pub first_seed: u64,
    pub runs: usize,
    pub stall_ms: Percentiles,
    pub max_delay_ms: Percentiles,
    pub impacted: Percentiles,
    pub failed: Percentiles,
    pub migration_failures: usize,
    pub migration_ms: Percentiles,
    /// Full report for the seed with the longest stall.
    pub worst: SimulationReport,
    /// Requests impacted under the worst seed with no migration at all.
    /// Non-zero means the workload is overloaded by itself.
    pub baseline_impacted: usize,
    pub holds: Vec<Hold>,
}
