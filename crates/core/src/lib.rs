//! Deterministic discrete-event simulation of PostgreSQL relation locks.
//!
//! Given a workload, connection pools and the locks a migration takes, it
//! predicts which requests stall, for how long, and why.

pub mod engine;
pub mod locks;
pub mod metrics;
pub mod model;
mod rng;
pub mod schedule;

pub use engine::{monte_carlo, simulate};
pub use metrics::summarize;
pub use schedule::schedule;
