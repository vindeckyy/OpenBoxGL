//! Quick Resume & Moments state-capture plumbing re-export.
//!
//! Adapter-specific Quick Resume ownership moved into `openbox-emulators::resume` beside `defs.rs`
//! and `settings.rs` (Work Package B1). All public items are re-exported here so existing callers
//! continue compiling unchanged.

pub use openbox_emulators::resume::*;
