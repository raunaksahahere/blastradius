//! Input and output types. Times in the public model are milliseconds relative
//! to the start of the migration, so requests before it have negative times.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::locks::LockMode;

#[derive(Debug, Clone, Serialize, Deserialize)]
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
}

fn default_deadlock_timeout() -> f64 {
    1000.0
}

impl Scenario {
    pub fn validate(&self) -> Result<(), String> {
        let duration = |what: &str, v: f64| {
            if v.is_finite() && v >= 0.0 {
                Ok(())
            } else {
                Err(format!("{what} must be a non-negative number, got {v}"))
            }
        };
        duration("warmup_ms", self.warmup_ms)?;
        duration("horizon_ms", self.horizon_ms)?;
        duration("slo_ms", self.slo_ms)?;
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
    /// Time during which at least one impacted request was in flight.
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

/// A lock the migration had to wait for.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MigrationWait {
    pub step: String,
    pub relation: String,
    pub mode: LockMode,
    pub waited_ms: f64,
    /// Names of the classes holding conflicting locks when the wait began.
    pub blockers: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MigrationReport {
    pub outcome: Outcome,
    pub duration_ms: f64,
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

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct MonteCarloReport {
    pub runs: usize,
    pub stall_ms: Percentiles,
    pub impacted: Percentiles,
    pub failed: Percentiles,
    pub migration_failures: usize,
    /// Full report for the seed with the longest stall.
    pub worst: SimulationReport,
    /// Requests impacted under the worst seed with no migration at all.
    /// Non-zero means the workload is overloaded by itself.
    pub baseline_impacted: usize,
}
