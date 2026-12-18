//! PostgreSQL's heavyweight lock manager, reduced to relation locks.
//!
//! The rules mirror `LockAcquireExtended`, `ProcSleep` and `ProcLockWakeup` in
//! the PostgreSQL source. The one that causes outages: a request must wait if
//! it conflicts with a lock that is held *or with one that is queued ahead*.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

pub type ActorId = usize;
type Mask = u16;

/// Names match `pg_locks.mode`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum LockMode {
    #[serde(rename = "AccessShareLock")]
    AccessShare,
    #[serde(rename = "RowShareLock")]
    RowShare,
    #[serde(rename = "RowExclusiveLock")]
    RowExclusive,
    #[serde(rename = "ShareUpdateExclusiveLock")]
    ShareUpdateExclusive,
    #[serde(rename = "ShareLock")]
    Share,
    #[serde(rename = "ShareRowExclusiveLock")]
    ShareRowExclusive,
    #[serde(rename = "ExclusiveLock")]
    Exclusive,
    #[serde(rename = "AccessExclusiveLock")]
    AccessExclusive,
}

impl LockMode {
    pub const ALL: [LockMode; 8] = [
        LockMode::AccessShare,
        LockMode::RowShare,
        LockMode::RowExclusive,
        LockMode::ShareUpdateExclusive,
        LockMode::Share,
        LockMode::ShareRowExclusive,
        LockMode::Exclusive,
        LockMode::AccessExclusive,
    ];

    const fn bit(self) -> Mask {
        1 << self as u16
    }

    /// Modes this one conflicts with; bit 0 is `AccessShare`.
    const fn conflict_mask(self) -> Mask {
        match self {
            LockMode::AccessShare => 0b1000_0000,
            LockMode::RowShare => 0b1100_0000,
            LockMode::RowExclusive => 0b1111_0000,
            LockMode::ShareUpdateExclusive => 0b1111_1000,
            LockMode::Share => 0b1110_1100,
            LockMode::ShareRowExclusive => 0b1111_1100,
            LockMode::Exclusive => 0b1111_1110,
            LockMode::AccessExclusive => 0b1111_1111,
        }
    }

    pub const fn conflicts_with(self, other: LockMode) -> bool {
        self.conflict_mask() & other.bit() != 0
    }
}

#[derive(Debug, Clone, Copy)]
struct Waiter {
    actor: ActorId,
    mode: LockMode,
}

#[derive(Debug, Default)]
struct Lock {
    holders: BTreeMap<ActorId, Mask>,
    queue: Vec<Waiter>,
}

impl Lock {
    fn held_by(&self, actor: ActorId) -> Mask {
        self.holders.get(&actor).copied().unwrap_or(0)
    }

    fn blocked_by_holder(&self, actor: ActorId, mode: LockMode) -> bool {
        self.holders
            .iter()
            .any(|(&holder, &mask)| holder != actor && mask & mode.conflict_mask() != 0)
    }

    fn grant(&mut self, actor: ActorId, mode: LockMode) {
        *self.holders.entry(actor).or_default() |= mode.bit();
    }

    /// Where a new waiter goes. An actor that already holds a lock blocking
    /// someone in the queue goes ahead of them, otherwise both would wait on
    /// each other forever.
    fn queue_position(&self, actor: ActorId) -> usize {
        let held = self.held_by(actor);
        self.queue
            .iter()
            .position(|w| w.mode.conflict_mask() & held != 0)
            .unwrap_or(self.queue.len())
    }

    /// Grants queued requests in order, skipping any that conflict with a
    /// holder or with a request still waiting ahead of them.
    fn wake(&mut self) -> Vec<ActorId> {
        let mut granted = Vec::new();
        let mut ahead: Mask = 0;
        let mut i = 0;
        while i < self.queue.len() {
            let Waiter { actor, mode } = self.queue[i];
            if mode.conflict_mask() & ahead == 0 && !self.blocked_by_holder(actor, mode) {
                self.queue.remove(i);
                self.grant(actor, mode);
                granted.push(actor);
            } else {
                ahead |= mode.bit();
                i += 1;
            }
        }
        granted
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Acquire {
    Granted,
    Queued,
    /// Waiting would deadlock with a request already in the queue.
    Deadlock,
}

/// All relation locks, indexed by a dense relation id.
#[derive(Debug)]
pub struct LockTable {
    locks: Vec<Lock>,
}

impl LockTable {
    pub fn new(relations: usize) -> Self {
        Self {
            locks: (0..relations).map(|_| Lock::default()).collect(),
        }
    }

    pub fn acquire(&mut self, actor: ActorId, relation: usize, mode: LockMode) -> Acquire {
        let lock = &mut self.locks[relation];
        if lock.held_by(actor) & mode.bit() != 0 {
            return Acquire::Granted;
        }
        let position = lock.queue_position(actor);
        if let Some(waiter) = lock.queue.get(position)
            && lock.held_by(waiter.actor) & mode.conflict_mask() != 0
        {
            return Acquire::Deadlock;
        }
        let ahead = lock.queue[..position]
            .iter()
            .fold(0, |mask, w| mask | w.mode.bit());
        if mode.conflict_mask() & ahead == 0 && !lock.blocked_by_holder(actor, mode) {
            lock.grant(actor, mode);
            return Acquire::Granted;
        }
        lock.queue.insert(position, Waiter { actor, mode });
        Acquire::Queued
    }

    /// Drops an actor's hold on a relation and any wait for it. Returns the
    /// actors whose requests were granted as a result.
    pub fn release(&mut self, actor: ActorId, relation: usize) -> Vec<ActorId> {
        let lock = &mut self.locks[relation];
        lock.holders.remove(&actor);
        lock.queue.retain(|w| w.actor != actor);
        lock.wake()
    }

    /// Actors whose held locks conflict with this request.
    pub fn blockers(&self, actor: ActorId, relation: usize, mode: LockMode) -> Vec<ActorId> {
        self.locks[relation]
            .holders
            .iter()
            .filter(|&(&holder, &mask)| holder != actor && mask & mode.conflict_mask() != 0)
            .map(|(&holder, _)| holder)
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::Acquire::*;
    use super::LockMode::*;
    use super::*;

    #[test]
    fn conflict_matrix_matches_postgres_documentation() {
        // Table 13.2, "Conflicting Lock Modes"; rows and columns in ALL order.
        let expected = [
            ".......X", "......XX", "....XXXX", "...XXXXX", "..XX.XXX", "..XXXXXX", ".XXXXXXX",
            "XXXXXXXX",
        ];
        for (row, a) in expected.iter().zip(LockMode::ALL) {
            for (cell, b) in row.chars().zip(LockMode::ALL) {
                assert_eq!(a.conflicts_with(b), cell == 'X', "{a:?} vs {b:?}");
                assert_eq!(a.conflicts_with(b), b.conflicts_with(a));
            }
        }
    }

    #[test]
    fn reader_queues_behind_waiting_access_exclusive() {
        let mut t = LockTable::new(1);
        assert_eq!(t.acquire(1, 0, AccessShare), Granted);
        assert_eq!(t.acquire(0, 0, AccessExclusive), Queued);
        assert_eq!(
            t.acquire(2, 0, AccessShare),
            Queued,
            "compatible with the holder, but not the queue"
        );
        assert_eq!(t.release(1, 0), vec![0]);
        assert_eq!(t.release(0, 0), vec![2]);
    }

    #[test]
    fn cancelled_wait_unblocks_everyone_behind_it() {
        let mut t = LockTable::new(1);
        t.acquire(1, 0, AccessShare);
        t.acquire(0, 0, AccessExclusive);
        t.acquire(2, 0, AccessShare);
        t.acquire(3, 0, RowExclusive);
        assert_eq!(t.release(0, 0), vec![2, 3]);
    }

    #[test]
    fn holder_upgrading_its_lock_jumps_the_queue() {
        let mut t = LockTable::new(1);
        t.acquire(1, 0, AccessShare);
        t.acquire(0, 0, AccessExclusive);
        assert_eq!(t.acquire(1, 0, RowExclusive), Granted);
    }

    #[test]
    fn waiter_compatible_with_those_ahead_is_granted_first() {
        let mut t = LockTable::new(1);
        t.acquire(1, 0, RowExclusive);
        assert_eq!(t.acquire(2, 0, Share), Queued);
        assert_eq!(
            t.acquire(3, 0, AccessShare),
            Granted,
            "Share and AccessShare are compatible"
        );
    }

    #[test]
    fn two_holders_upgrading_past_each_other_deadlock_at_once() {
        let mut t = LockTable::new(1);
        t.acquire(0, 0, AccessShare);
        t.acquire(1, 0, AccessShare);
        assert_eq!(t.acquire(0, 0, AccessExclusive), Queued);
        assert_eq!(t.acquire(1, 0, AccessExclusive), Deadlock);
    }
}
