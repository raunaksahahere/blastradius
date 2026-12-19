//! End-to-end behaviour of the simulator on hand-checkable scenarios.

use blastradius_core::model::{Outcome, Scenario};
use blastradius_core::{monte_carlo, schedule, simulate};
use serde_json::{Value, json};

fn lock(relation: &str, mode: &str) -> Value {
    json!({"relation": relation, "mode": format!("{mode}Lock")})
}

/// An 8s report is 1s in when an instant ALTER arrives; checkout runs at t=2s.
fn slow_report() -> Value {
    json!({
        "format": 1,
        "pools": {"app": 2, "analytics": 1},
        "classes": [
            {"name": "report", "pool": "analytics", "at_ms": [-1000.0], "duration_ms": 8000.0,
             "locks": [lock("orders", "AccessShare")]},
            {"name": "checkout", "pool": "app", "at_ms": [2000.0], "duration_ms": 10.0,
             "locks": [lock("orders", "RowExclusive")]},
        ],
        "migration": [{"steps": [
            {"label": "ALTER", "locks": [lock("orders", "AccessExclusive")], "duration_ms": 5.0}
        ]}],
        "warmup_ms": 1000.0, "horizon_ms": 20000.0, "slo_ms": 100.0
    })
}

fn parse(v: Value) -> Scenario {
    serde_json::from_value(v).unwrap()
}

#[test]
fn lock_queue_turns_an_instant_alter_into_an_outage() {
    let r = simulate(&parse(slow_report()), 0).unwrap();
    assert_eq!(r.migration.outcome, Outcome::Completed);
    assert_eq!(r.migration.duration_ms, 7005.0);
    let wait = &r.migration.waits[0];
    assert_eq!(
        (wait.waited_ms, wait.blockers.as_slice()),
        (7000.0, &["report".to_string()][..])
    );
    // Checkout arrives at 2000, is let through at 7005, finishes at 7015.
    assert_eq!(r.summary.impacted, 1);
    assert_eq!(r.summary.max_delay_ms, 5005.0);
    assert_eq!(r.summary.stall_ms, 5005.0);
}

#[test]
fn lock_timeout_bounds_the_outage() {
    let mut v = slow_report();
    v["migration"][0]["steps"][0]["lock_timeout_ms"] = json!(2500.0);
    let r = simulate(&parse(v), 0).unwrap();
    assert_eq!(r.migration.outcome, Outcome::LockTimeout);
    assert_eq!(r.summary.max_delay_ms, 500.0);
}

#[test]
fn stalled_pool_takes_down_requests_for_unrelated_tables() {
    let mut v = slow_report();
    v["classes"][1]["at_ms"] = json!([1000.0, 1001.0]);
    v["classes"].as_array_mut().unwrap().push(json!({
        "name": "health", "pool": "app", "at_ms": [3000.0], "duration_ms": 1.0,
        "locks": [lock("unrelated", "AccessShare")]
    }));
    let r = simulate(&parse(v), 0).unwrap();
    assert_eq!(r.summary.classes[2].impacted, 1);
    // Queued at 3000 until checkout frees a connection at 7015.
    assert_eq!(r.pool_exhausted_ms["app"], 4015.0);
}

#[test]
fn locks_are_held_to_the_end_of_the_transaction() {
    let mut v = slow_report();
    v["classes"] = json!([{"name": "read", "pool": "app", "at_ms": [10.0], "duration_ms": 1.0,
        "locks": [lock("orders", "AccessShare")]}]);
    let ddl =
        json!({"label": "ALTER", "locks": [lock("orders", "AccessExclusive")], "duration_ms": 5.0});
    let backfill = json!({"label": "UPDATE other", "locks": [lock("other", "RowExclusive")], "duration_ms": 3000.0});

    v["migration"] = json!([{"steps": [ddl, backfill]}]);
    assert_eq!(
        simulate(&parse(v.clone()), 0).unwrap().summary.max_delay_ms,
        2995.0
    );

    v["migration"] = json!([{"steps": [ddl]}, {"steps": [backfill]}]);
    assert_eq!(simulate(&parse(v), 0).unwrap().summary.max_delay_ms, 0.0);
}

#[test]
fn opposite_lock_order_deadlocks_and_one_side_aborts() {
    let mut v = slow_report();
    // The migration holds a and wants b from t=10. The query holds b, wants a.
    v["classes"] = json!([{"name": "join", "pool": "app", "at_ms": [5.0], "duration_ms": 1.0,
        "locks": [lock("b", "AccessShare"), lock("a", "AccessShare")]}]);
    v["migration"] = json!([{"steps": [
        {"label": "ALTER a", "locks": [lock("a", "AccessExclusive")], "duration_ms": 10.0},
        {"label": "ALTER b", "locks": [lock("b", "AccessExclusive")], "duration_ms": 10.0},
    ]}]);
    let r = simulate(&parse(v), 0).unwrap();
    // At 1005ms the query has waited for deadlock_timeout first, so it is killed.
    assert_eq!(r.migration.outcome, Outcome::Completed);
    assert_eq!(r.migration.duration_ms, 1015.0);
    assert_eq!(r.summary.failed, 1);
}

#[test]
fn same_seed_same_result() {
    let mut v = slow_report();
    v["classes"][1]["rate_per_sec"] = json!(200.0);
    v["classes"][1]["distribution"] = json!("exponential");
    let s = parse(v);
    assert_eq!(simulate(&s, 7).unwrap(), simulate(&s, 7).unwrap());
    assert_ne!(schedule(&s, 7)[1].at_ms, schedule(&s, 8)[1].at_ms);
    let rate = schedule(&s, 7).len() as f64 / 21.0;
    assert!((rate - 200.0).abs() < 15.0, "observed {rate}/s");
}

#[test]
fn monte_carlo_reports_the_worst_seed_and_a_clean_baseline() {
    let mut v = slow_report();
    v["classes"][1]["rate_per_sec"] = json!(20.0);
    let s = parse(v);
    let mc = monte_carlo(&s, 0, 50).unwrap();
    assert_eq!(mc.baseline_impacted, 0);
    assert_eq!(mc.stall_ms.max, mc.worst.summary.stall_ms);
    assert_eq!(simulate(&s, mc.worst.seed).unwrap(), mc.worst);
    assert!(monte_carlo(&s, 0, 0).is_err());
}

#[test]
fn invalid_input_is_rejected() {
    let mut v = slow_report();
    v["classes"][0]["pool"] = json!("nope");
    assert!(simulate(&parse(v), 0).unwrap_err().contains("unknown pool"));
    let mut v = slow_report();
    v["format"] = json!(99);
    assert!(simulate(&parse(v), 0).unwrap_err().contains("format 99"));
    let mut v = slow_report();
    v["classes"][0]["duration_ms"] = json!(-1.0);
    assert!(simulate(&parse(v), 0).is_err());
}

#[test]
fn retries_wait_out_the_blocker_in_short_stalls() {
    let mut v = slow_report();
    v["migration"][0]["steps"][0]["lock_timeout_ms"] = json!(500.0);
    v["retry"] = json!({"attempts": 10, "delay_ms": 1000.0});
    let r = simulate(&parse(v.clone()), 0).unwrap();
    // Attempts at 0, 1500, ... 6000, 7500. The report ends at 7000.
    assert_eq!(
        (r.migration.outcome, r.migration.retries),
        (Outcome::Completed, 5)
    );
    assert_eq!(r.migration.duration_ms, 7505.0);
    assert_eq!(
        r.summary.max_delay_ms, 0.0,
        "checkout at 2000 falls between attempts"
    );

    v["retry"]["attempts"] = json!(2);
    let r = simulate(&parse(v), 0).unwrap();
    assert_eq!(
        (r.migration.outcome, r.migration.retries),
        (Outcome::LockTimeout, 2)
    );
}

#[test]
fn concurrent_index_waits_without_blocking_anyone() {
    let mut v = slow_report();
    v["migration"] = json!([{"steps": [
        {"label": "CIC", "locks": [lock("orders", "ShareUpdateExclusive")], "duration_ms": 100.0,
         "wait_for": {"lockers": "ShareLock"}},
        {"label": "CIC", "locks": [], "duration_ms": 0.0, "wait_for": "transactions"},
    ]}]);
    let r = simulate(&parse(v.clone()), 0).unwrap();
    assert_eq!(r.summary.impacted, 0);
    // The report only reads, so the build starts at once; then it waits it out.
    assert_eq!(r.migration.duration_ms, 7000.0);
    assert_eq!(r.migration.waits.len(), 1);
    assert_eq!(r.migration.waits[0].lock, None);
    assert_eq!(r.migration.waits[0].blockers, ["report"]);

    v["classes"][0]["locks"] = json!([lock("orders", "RowExclusive")]);
    assert_eq!(
        simulate(&parse(v.clone()), 0)
            .unwrap()
            .migration
            .duration_ms,
        7100.0
    );

    v["migration"][0]["steps"][0]["lock_timeout_ms"] = json!(500.0);
    v["retry"] = json!({"attempts": 5, "delay_ms": 0.0});
    let r = simulate(&parse(v), 0).unwrap();
    assert_eq!(
        (r.migration.outcome, r.migration.retries),
        (Outcome::LockTimeout, 0)
    );
}

#[test]
fn holds_list_only_locks_that_hurt_the_workload() {
    let mut v = slow_report();
    v["migration"] = json!([{"steps": [
        {"label": "FK", "locks": [lock("orders", "ShareRowExclusive"), lock("idle", "AccessExclusive")],
         "duration_ms": 10.0},
        {"label": "UPDATE", "locks": [lock("orders", "RowExclusive")], "duration_ms": 500.0},
    ]}]);
    let holds = parse(v).holds();
    assert_eq!(holds.len(), 1);
    assert_eq!(
        (holds[0].held_ms, &holds[0].blocks[..]),
        (510.0, &["checkout".to_string()][..])
    );
}

#[test]
fn connection_overhead_slows_recovery_but_holds_no_locks() {
    let mut v = slow_report();
    v["pools"]["app"] = json!(1);
    v["classes"][1]["at_ms"] = json!([1000.0, 1001.0, 1002.0]);
    v["connection_overhead_ms"] = json!(50.0);
    let r = simulate(&parse(v), 0).unwrap();
    // Let through at 7005, then one every 10 + 50 ms.
    assert_eq!(r.summary.max_delay_ms, 7005.0 + 2.0 * 60.0 - 1002.0);
    assert_eq!(r.migration.duration_ms, 7005.0);
}
