pub mod account;
pub mod ack;
pub mod conversation;
pub mod delivery;
pub mod frontier;
pub mod im_envelope;
pub mod ipc;
pub mod message;
pub mod proto;
pub mod recipient;
pub mod session;
pub mod streak;
pub mod transport;
pub mod types;
pub mod websocket;

pub fn version() -> &'static str {
    env!("CARGO_PKG_VERSION")
}
