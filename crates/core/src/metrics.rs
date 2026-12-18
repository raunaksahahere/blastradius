use crate::model::{ClassImpact, Percentiles, Record, Summary};

const TIMELINE_BUCKETS: usize = 60;

/// Used for simulated and measured runs alike, so the two are comparable.
pub fn summarize(records: &[Record], classes: usize, slo_ms: f64) -> Summary {
    let mut summary = Summary {
        total: records.len(),
        classes: (0..classes)
            .map(|class| ClassImpact {
                class,
                ..Default::default()
            })
            .collect(),
        ..Default::default()
    };
    let mut stalled = Vec::new();
    for r in records {
        let delay = (r.finish_ms - r.arrival_ms - r.nominal_ms).max(0.0);
        let impacted = !r.ok || delay > slo_ms;
        let class = &mut summary.classes[r.class];
        class.total += 1;
        class.impacted += usize::from(impacted);
        class.failed += usize::from(!r.ok);
        class.max_delay_ms = class.max_delay_ms.max(delay);
        summary.impacted += usize::from(impacted);
        summary.failed += usize::from(!r.ok);
        summary.max_delay_ms = summary.max_delay_ms.max(delay);
        if impacted {
            // Without the request's own running time: a long report that was
            // held up for a second is a second of stall.
            let nominal = if r.ok { r.nominal_ms } else { 0.0 };
            stalled.push((r.arrival_ms, r.finish_ms - nominal));
        }
    }

    stalled.sort_by(|a, b| a.0.total_cmp(&b.0));
    if let Some(&(start, _)) = stalled.first() {
        summary.stall_start_ms = start;
        let mut covered_to = start;
        for (from, to) in stalled {
            summary.stall_ms += (to - from.max(covered_to)).max(0.0);
            covered_to = covered_to.max(to);
        }
        summary.stall_end_ms = covered_to;
    }

    let from = records
        .iter()
        .map(|r| r.arrival_ms)
        .fold(f64::INFINITY, f64::min);
    let to = records
        .iter()
        .map(|r| r.finish_ms)
        .fold(f64::NEG_INFINITY, f64::max);
    if from < to {
        summary.timeline_span_ms = (from, to);
        let width = (to - from) / TIMELINE_BUCKETS as f64;
        summary.timeline = (0..TIMELINE_BUCKETS)
            .map(|i| {
                let t = from + (i as f64 + 0.5) * width;
                records
                    .iter()
                    .filter(|r| r.arrival_ms + r.nominal_ms + slo_ms <= t && t < r.finish_ms)
                    .count()
            })
            .collect();
    }
    summary
}

pub(crate) fn percentiles(mut values: Vec<f64>) -> Percentiles {
    values.sort_by(f64::total_cmp);
    let at = |q: f64| {
        let rank = (q * values.len() as f64).ceil() as usize;
        values[rank.clamp(1, values.len()) - 1]
    };
    Percentiles {
        p50: at(0.50),
        p95: at(0.95),
        max: at(1.0),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn record(arrival_ms: f64, finish_ms: f64, ok: bool) -> Record {
        Record {
            class: 0,
            arrival_ms,
            finish_ms,
            nominal_ms: 10.0,
            ok,
        }
    }

    #[test]
    fn stall_is_the_union_of_impacted_requests() {
        let s = summarize(
            &[
                record(0.0, 1000.0, true),
                record(500.0, 1500.0, true),
                record(2000.0, 2010.0, true), // on time
                record(5000.0, 6000.0, true),
            ],
            1,
            100.0,
        );
        assert_eq!((s.total, s.impacted, s.failed), (4, 3, 0));
        assert_eq!(s.stall_ms, 1490.0 + 990.0);
        assert_eq!((s.stall_start_ms, s.stall_end_ms), (0.0, 5990.0));
        assert_eq!(s.max_delay_ms, 990.0);
    }

    #[test]
    fn failed_requests_count_as_impacted_however_fast() {
        let s = summarize(&[record(0.0, 5.0, false)], 1, 100.0);
        assert_eq!((s.impacted, s.failed), (1, 1));
    }

    #[test]
    fn empty_input_is_fine() {
        assert_eq!(summarize(&[], 0, 100.0), Summary::default());
    }

    #[test]
    fn percentiles_use_nearest_rank() {
        let p = percentiles((1..=100).map(f64::from).collect());
        assert_eq!((p.p50, p.p95, p.max), (50.0, 95.0, 100.0));
    }
}
