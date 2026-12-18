//! JSON in, JSON out. The boundary stays this thin on purpose: the scenario
//! file on disk, the Python objects and the Rust types are one format.

use blastradius_core::model::{Record, Scenario};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use serde::{Serialize, de::DeserializeOwned};

fn parse<T: DeserializeOwned>(json: &str) -> PyResult<T> {
    serde_json::from_str(json).map_err(|e| PyValueError::new_err(e.to_string()))
}

fn dump<T: Serialize>(value: &T) -> PyResult<String> {
    serde_json::to_string(value).map_err(|e| PyValueError::new_err(e.to_string()))
}

#[pymodule]
mod _core {
    use super::*;

    #[pymodule_export]
    #[allow(non_upper_case_globals)]
    const __version__: &str = env!("CARGO_PKG_VERSION");

    #[pyfunction]
    fn schedule(scenario: &str, seed: u64) -> PyResult<String> {
        let scenario: Scenario = parse(scenario)?;
        scenario.validate().map_err(PyValueError::new_err)?;
        dump(&blastradius_core::schedule(&scenario, seed))
    }

    #[pyfunction]
    fn simulate(py: Python<'_>, scenario: &str, seed: u64) -> PyResult<String> {
        let scenario: Scenario = parse(scenario)?;
        let report = py.detach(|| blastradius_core::simulate(&scenario, seed));
        dump(&report.map_err(PyValueError::new_err)?)
    }

    #[pyfunction]
    fn monte_carlo(py: Python<'_>, scenario: &str, seed: u64, runs: usize) -> PyResult<String> {
        let scenario: Scenario = parse(scenario)?;
        let report = py.detach(|| blastradius_core::monte_carlo(&scenario, seed, runs));
        dump(&report.map_err(PyValueError::new_err)?)
    }

    #[pyfunction]
    fn summarize(records: &str, classes: usize, slo_ms: f64) -> PyResult<String> {
        let records: Vec<Record> = parse(records)?;
        if records.iter().any(|r| r.class >= classes) {
            return Err(PyValueError::new_err("record refers to an unknown class"));
        }
        dump(&blastradius_core::summarize(&records, classes, slo_ms))
    }
}
