use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::error::Error as StdError;
use thiserror::Error;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DeliveryStatus {
    Pending,
    Sending,
    SentUnconfirmed,
    Verifying,
    Verified,
    ConfirmedNotSent,
    Skipped,
    Unconfirmed,
    AcknowledgedUnconfirmed,
}

impl std::fmt::Display for DeliveryStatus {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Pending => write!(f, "PENDING"),
            Self::Sending => write!(f, "SENDING"),
            Self::SentUnconfirmed => write!(f, "SENT_UNCONFIRMED"),
            Self::Verifying => write!(f, "VERIFYING"),
            Self::Verified => write!(f, "VERIFIED"),
            Self::ConfirmedNotSent => write!(f, "CONFIRMED_NOT_SENT"),
            Self::Skipped => write!(f, "SKIPPED"),
            Self::Unconfirmed => write!(f, "UNCONFIRMED"),
            Self::AcknowledgedUnconfirmed => write!(f, "ACKNOWLEDGED_UNCONFIRMED"),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AccountInfo {
    pub user_id: String,
    pub username: String,
    pub screen_name: String,
    pub is_login: bool,
    pub avatar_url: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecipientProfile {
    pub user_id: String,
    pub unique_id: String, // username / handle
    pub nick_name: String, // display name
    pub avatar_url: Option<String>,
    pub follow_status: Option<i32>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StreakInfo {
    pub conversation_id: String,
    pub streak_count: u32,
    pub is_active: bool,
    pub expire_timestamp_ms: u64,
    pub update_timestamp_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImMessage {
    pub conversation_id: String,
    pub server_message_id: u64,
    #[serde(default)]
    pub create_time_us: u64,
    pub create_time_ms: u64,
    pub message_type: u32,
    pub sender_uid: u64,
    pub content: String,
    pub client_message_id: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DiscoveredConversation {
    pub conversation_id: String,
    pub participant_uid: String,
    pub last_message_timestamp: u64,
    pub read_index: u64,
    pub max_index: u64,
    pub unread_count: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct DiscoveredRecipient {
    pub recipient_uid: String,
    pub username: String,
    pub display_name: String,
    pub avatar_url: Option<String>,
    pub conversation_id: String,
    pub last_message_timestamp: u64,
    pub read_index: u64,
    pub max_index: u64,
    pub has_unread: bool,
    #[serde(default)]
    pub profile_resolved: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SendExecutionResult {
    pub recipient_username: String,
    pub recipient_uid: String,
    pub status: DeliveryStatus,
    pub client_message_id: String,
    pub server_message_id: Option<u64>,
    pub timestamp_ms: u64,
    pub detail: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum TransportFailureCategory {
    /// 1. DNS or initial connect failure before socket is established (0 bytes transmitted)
    DnsOrConnectFailure,
    /// 2. Remote host explicitly refused the TCP connection (0 bytes transmitted)
    ConnectionRefused,
    /// 3. TLS handshake failure before request transmission (0 bytes transmitted)
    TlsHandshakeFailure,
    /// 4. Failure occurred while writing the request body to the wire (ambiguous transmission)
    RequestBodyWriteFailure,
    /// 5. Connection reset after request transmission may have started (ambiguous transmission)
    ConnectionReset,
    /// 6. Timeout while waiting for server response headers after sending request (ambiguous)
    ResponseTimeout,
    /// 7. Response body read failure after HTTP response headers were received (definitely transmitted)
    ResponseBodyReadFailure,
    /// Other ambiguous network failure where zero-bytes cannot be definitively established
    AmbiguousNetworkError,
}

impl TransportFailureCategory {
    /// Returns true ONLY when the transport layer can definitively establish
    /// that no request mutation bytes were transmitted to the remote server.
    pub fn is_definitely_not_transmitted(&self) -> bool {
        matches!(
            self,
            Self::DnsOrConnectFailure | Self::ConnectionRefused | Self::TlsHandshakeFailure
        )
    }

    /// Maps the transport failure to the strict delivery verification status.
    pub fn to_delivery_status(&self) -> DeliveryStatus {
        if self.is_definitely_not_transmitted() {
            DeliveryStatus::ConfirmedNotSent
        } else {
            DeliveryStatus::Unconfirmed
        }
    }

    /// Classify a reqwest error into a definitive transport failure category.
    pub fn from_reqwest_error(err: &reqwest::Error) -> Self {
        // Inspect the error chain for underlying I/O or TLS causes
        let mut source = err.source();
        while let Some(src) = source {
            if let Some(io_err) = src.downcast_ref::<std::io::Error>() {
                match io_err.kind() {
                    std::io::ErrorKind::ConnectionRefused => {
                        return Self::ConnectionRefused;
                    }
                    std::io::ErrorKind::ConnectionReset => {
                        return Self::ConnectionReset;
                    }
                    _ => {}
                }
            }
            let s_lower = src.to_string().to_lowercase();
            if s_lower.contains("connection refused") {
                return Self::ConnectionRefused;
            }
            if s_lower.contains("connection reset") {
                return Self::ConnectionReset;
            }
            if s_lower.contains("certificate")
                || s_lower.contains("handshake")
                || s_lower.contains("tls")
                || s_lower.contains("ssl")
                || s_lower.contains("unknownissuer")
                || s_lower.contains("certverify")
            {
                return Self::TlsHandshakeFailure;
            }
            if s_lower.contains("dns")
                || s_lower.contains("failed to lookup")
                || s_lower.contains("resolve")
                || s_lower.contains("name resolution")
            {
                return Self::DnsOrConnectFailure;
            }
            source = src.source();
        }

        let err_str = err.to_string().to_lowercase();
        if err_str.contains("connection refused") {
            return Self::ConnectionRefused;
        }
        if err_str.contains("connection reset") {
            return Self::ConnectionReset;
        }
        if err_str.contains("certificate")
            || err_str.contains("handshake")
            || err_str.contains("tls")
            || err_str.contains("ssl")
        {
            return Self::TlsHandshakeFailure;
        }
        if err_str.contains("dns")
            || err_str.contains("failed to lookup")
            || err_str.contains("resolve")
            || err_str.contains("name resolution")
        {
            return Self::DnsOrConnectFailure;
        }

        if err.is_connect() {
            return Self::DnsOrConnectFailure;
        }

        if err.is_body() {
            return Self::RequestBodyWriteFailure;
        }

        if err.is_timeout() {
            return Self::ResponseTimeout;
        }

        Self::AmbiguousNetworkError
    }
}

#[derive(Error, Debug)]
pub enum EngineError {
    #[error("Session expired or invalid: {0}")]
    SessionExpired(String),

    #[error("Recipient not found or ambiguous: {0}")]
    RecipientNotFound(String),

    #[error("Protobuf codec error: {0}")]
    ProtobufError(String),

    #[error("Network HTTP error: {0}")]
    Network(#[from] reqwest::Error),

    #[error("HTTP transport failure ({category:?}): {error}")]
    TransportFailure {
        category: TransportFailureCategory,
        error: String,
    },

    #[error("IO error: {0}")]
    Io(#[from] std::io::Error),

    #[error("JSON serialization error: {0}")]
    Json(#[from] serde_json::Error),

    #[error("Delivery verification failed: {0}")]
    VerificationFailed(String),

    #[error("Delivery confirmed not sent: {0}")]
    ConfirmedNotSent(String),

    #[error("Delivery unconfirmed (no retry allowed): {0}")]
    UnconfirmedDelivery(String),

    #[error("Missing session context: {0}")]
    MissingSessionContext(String),

    #[error("Unsupported message type: {0}")]
    UnsupportedMessageType(String),

    #[error("Internal engine error: {0}")]
    Internal(String),
}

impl EngineError {
    pub fn is_timeout(&self) -> bool {
        match self {
            EngineError::Network(err) => err.is_timeout(),
            EngineError::TransportFailure { category, .. } => {
                matches!(category, TransportFailureCategory::ResponseTimeout)
            }
            _ => false,
        }
    }

    pub fn transport_category(&self) -> Option<TransportFailureCategory> {
        match self {
            EngineError::TransportFailure { category, .. } => Some(*category),
            _ => None,
        }
    }
}

pub mod ws_error_codes {
    pub const MISSING_SESSION_CONTEXT: &str = "MISSING_SESSION_CONTEXT";
    pub const TLS_FAILURE: &str = "TLS_FAILURE";
    pub const WEBSOCKET_UPGRADE_REJECTED: &str = "WEBSOCKET_UPGRADE_REJECTED";
    pub const WEBSOCKET_TIMEOUT: &str = "WEBSOCKET_TIMEOUT";
    pub const CONNECTION_FAILURE: &str = "CONNECTION_FAILURE";
}

/// Structured result of an isolated, non-mutating WebSocket handshake validation.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HandshakeValidationResult {
    pub success: bool,
    pub http_status: u16,
    pub gateway_url: String,
    pub response_headers: HashMap<String, String>,
    pub subprotocol: Option<String>,
    pub latency_ms: u64,
    pub error_code: Option<String>,
    pub error_message: Option<String>,
}

impl HandshakeValidationResult {
    pub fn failure(
        error_code: &'static str,
        error_message: String,
        gateway_url: String,
        http_status: u16,
        latency_ms: u64,
    ) -> Self {
        Self {
            success: false,
            http_status,
            gateway_url,
            response_headers: HashMap::new(),
            subprotocol: None,
            latency_ms,
            error_code: Some(error_code.to_string()),
            error_message: Some(error_message),
        }
    }
}
