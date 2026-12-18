use crate::model::{Arrival, Class, Distribution, Scenario};
use crate::rng::Rng;

/// Long enough for pools to settle.
const MIN_LEAD_MS: f64 = 1000.0;

/// How early a class must start to be in steady state when the migration does.
///
/// An hour-long transaction needs an hour. Generating an hour of every fast
/// query along with it would be wasted: those requests finish long before.
fn lead_ms(scenario: &Scenario, class: &Class) -> f64 {
    let lifetimes = match class.distribution {
        Distribution::Fixed => 1.0,
        Distribution::Exponential => 5.0,
    };
    scenario
        .warmup_ms
        .min(MIN_LEAD_MS.max(lifetimes * class.duration_ms))
}

/// Every request the workload will issue, ordered by arrival.
pub fn schedule(scenario: &Scenario, seed: u64) -> Vec<Arrival> {
    let mut arrivals = Vec::new();
    for (class, spec) in scenario.classes.iter().enumerate() {
        let mut gaps = Rng::new(seed, 2 * class as u64);
        let mut durations = Rng::new(seed, 2 * class as u64 + 1);
        let mut push = |at_ms| {
            arrivals.push(Arrival {
                class,
                at_ms,
                duration_ms: match spec.distribution {
                    Distribution::Fixed => spec.duration_ms,
                    Distribution::Exponential => durations.exponential(spec.duration_ms),
                },
            })
        };
        spec.at_ms.iter().for_each(|&t| push(t));
        if spec.rate_per_sec > 0.0 {
            let mean_gap = 1000.0 / spec.rate_per_sec;
            let mut t = -lead_ms(scenario, spec) + gaps.exponential(mean_gap);
            while t < scenario.horizon_ms {
                push(t);
                t += gaps.exponential(mean_gap);
            }
        }
    }
    arrivals.sort_by(|a, b| a.at_ms.total_cmp(&b.at_ms).then(a.class.cmp(&b.class)));
    arrivals
}
