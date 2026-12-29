use crate::ack::{verify_ack, AckVerification};
use crate::conversation::ConversationClient;
use crate::frontier::{FrontierFrame, HeaderEntry};
use crate::im_envelope::ImEnvelope;
use crate::message::{SendMessageRequest, VideoCardPayload};
use crate::session::Session;
use crate::types::{
    ws_error_codes, EngineError, HandshakeValidationResult, TransportFailureCategory,
};
use futures_util::{SinkExt, StreamExt};
use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio_tungstenite::connect_async;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::protocol::Message;
use tracing::{debug, info, warn};

static GLOBAL_SEQ_COUNTER: AtomicU64 = AtomicU64::new(1);

/// Generates a strictly monotonic sequence ID for request/ACK correlation.
pub fn next_sequence_id() -> u64 {
    let now_ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64;
    let seq = GLOBAL_SEQ_COUNTER.fetch_add(1, Ordering::Relaxed);
    now_ms.wrapping_mul(1000).wrapping_add(seq % 1000)
}

/// Parameters required to construct and dispatch a Native TikTok Video Card.
#[derive(Debug, Clone)]
pub struct VideoCardSendParams<'a> {
    pub recipient_uid: &'a str,
    pub sender_uid: &'a str,
    pub conversation_short_id: u64,
    pub item_id: &'a str,
    pub author_uid: &'a str,
    pub author_sec_uid: &'a str,
    pub author_name: &'a str,
    pub thumb_url: &'a str,
    pub cover_url: &'a str,
    pub cover_width: Option<u32>,
    pub cover_height: Option<u32>,
}

/// Constructs a complete FrontierFrame for a Native Video Card mutation.
pub fn build_video_card_frame(
    params: &VideoCardSendParams,
    session: &Session,
    device_id: &str,
    seq_id: u64,
    client_message_id: &str,
) -> Result<FrontierFrame, EngineError> {
    // 1. Build Video Card JSON
    let card = VideoCardPayload::new(
        params.item_id,
        params.author_uid,
        params.author_sec_uid,
        params.author_name,
        params.thumb_url,
        params.cover_url,
        params.cover_width,
        params.cover_height,
    );
    let card_json = card.to_json()?;

    // 2. Build canonical conversation ID using single source of truth: 0:1:<min_uid>:<max_uid>
    let conv_id =
        ConversationClient::build_conversation_id(params.recipient_uid, params.sender_uid);

    // 3. Build Service 609 SendMessageRequest
    let req = SendMessageRequest::new_video_card(
        conv_id,
        params.conversation_short_id,
        client_message_id,
        card_json,
    );
    let s609_payload = req.encode_to_envelope_payload();

    // 4. Build IM Envelope
    let im_headers = vec![
        HeaderEntry::new("aid", "1988"),
        HeaderEntry::new("app_name", "tiktok_web"),
        HeaderEntry::new("channel", "web"),
        HeaderEntry::new("device_platform", "web_pc"),
        HeaderEntry::new("os", "linux"),
    ];
    let envelope = ImEnvelope::new_request(device_id, s609_payload, im_headers);
    let envelope_bytes = envelope.encode();

    // 5. Build FrontierFrame
    let mut frontier_headers = vec![
        HeaderEntry::new("aid", "1988"),
        HeaderEntry::new("app_name", "tiktok_web"),
        HeaderEntry::new("channel", "web"),
        HeaderEntry::new("device_platform", "web_pc"),
        HeaderEntry::new("device_id", device_id),
        HeaderEntry::new("os", "linux"),
    ];
    if let Some(vfp) = session.get_cookie("s_v_web_id") {
        frontier_headers.push(HeaderEntry::new("verifyFp", vfp));
    }

    Ok(FrontierFrame::new_request(
        seq_id,
        frontier_headers,
        envelope_bytes,
    ))
}

/// Normalizes a `ttwid` cookie value for WebSocket gateway URL construction.
///
/// Invariant:
/// - Accepts either pre-percent-encoded (e.g., `1%7Ctoken%7Ctimestamp%7Csig`) or raw (`1|token|timestamp|sig`).
/// - If percent-encoded, validates percent sequences and decodes exactly ONCE.
/// - Validates the 4-part pipe-delimited structure (`version|token|timestamp|signature`) starting with version 1.
/// - Returns the normalized string with raw `|` delimiters so that `url.query_pairs_mut().append_pair("ttwid", ...)`
///   encodes pipe delimiters exactly once to `%7C` on the wire without double-encoding to `%257C`.
/// - Rejects malformed percent-encoding (e.g. `%ZZ` or incomplete `%`) and structurally invalid formats.
/// - Does NOT mutate original session context or repeatedly decode.
pub fn normalize_ttwid(raw: &str) -> Result<String, EngineError> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Err(EngineError::MissingSessionContext(
            "Missing or empty 'ttwid' cookie".to_string(),
        ));
    }

    let decoded_str = if trimmed.contains('%') {
        let bytes = trimmed.as_bytes();
        let mut decoded_bytes = Vec::with_capacity(bytes.len());
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i] == b'%' {
                if i + 2 >= bytes.len() {
                    return Err(EngineError::MissingSessionContext(
                        "Malformed percent-encoding in 'ttwid' cookie: incomplete percent escape sequence".to_string(),
                    ));
                }
                let h1 = bytes[i + 1];
                let h2 = bytes[i + 2];
                if !h1.is_ascii_hexdigit() || !h2.is_ascii_hexdigit() {
                    return Err(EngineError::MissingSessionContext(
                        "Malformed percent-encoding in 'ttwid' cookie: non-hex characters in escape sequence".to_string(),
                    ));
                }
                let hex_str = std::str::from_utf8(&bytes[i + 1..=i + 2]).map_err(|_| {
                    EngineError::MissingSessionContext(
                        "Malformed percent-encoding in 'ttwid' cookie".to_string(),
                    )
                })?;
                let byte = u8::from_str_radix(hex_str, 16).map_err(|_| {
                    EngineError::MissingSessionContext(
                        "Malformed percent-encoding in 'ttwid' cookie".to_string(),
                    )
                })?;
                decoded_bytes.push(byte);
                i += 3;
            } else {
                decoded_bytes.push(bytes[i]);
                i += 1;
            }
        }
        String::from_utf8(decoded_bytes).map_err(|_| {
            EngineError::MissingSessionContext(
                "Invalid UTF-8 in percent-decoded 'ttwid' cookie".to_string(),
            )
        })?
    } else {
        trimmed.to_string()
    };

    // Structural validation: 4 pipe-delimited components (version|token|timestamp|signature)
    let parts: Vec<&str> = decoded_str.split('|').collect();
    if parts.len() != 4
        || parts[0] != "1"
        || parts[1].is_empty()
        || parts[2].is_empty()
        || parts[3].is_empty()
    {
        return Err(EngineError::MissingSessionContext(
            "Structurally invalid 'ttwid' cookie format: expected 4 non-empty pipe-delimited components starting with version 1".to_string(),
        ));
    }

    Ok(decoded_str)
}

/// Native Rust WebSocket client for TikTok Direct Messaging.
pub struct WebSocketSender<'a> {
    pub session: &'a Session,
    pub custom_ws_url: Option<String>,
    pub timeout_duration: Duration,
}

impl<'a> WebSocketSender<'a> {
    pub const DEFAULT_WS_URL: &'static str = "wss://im-ws-sg.tiktok.com/ws/v2";
    pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(5);
    pub const AID: &'static str = "1459";
    pub const FPID: &'static str = "9";
    pub const IM_ACCESS_KEY: &'static str = "b9c7f7cbe503ef188d7d37ab871eca38";
    pub const DEVICE_PLATFORM: &'static str = "web";
    pub const SEC_WEBSOCKET_PROTOCOL: &'static str = "binary, base64, pbbp2";

    pub fn new(session: &'a Session) -> Self {
        Self {
            session,
            custom_ws_url: None,
            timeout_duration: Self::DEFAULT_TIMEOUT,
        }
    }

    pub fn with_custom_url(mut self, url: impl Into<String>) -> Self {
        self.custom_ws_url = Some(url.into());
        self
    }

    pub fn with_timeout(mut self, timeout: Duration) -> Self {
        self.timeout_duration = timeout;
        self
    }

    /// Resolves the authenticated WebSocket endpoint URL.
    ///
    /// Constructs the authentic TikTok Web IM gateway URL using `aid=1459`, `fpid=9`,
    /// the verified public IM `access_key`, `device_platform=web`, and the dynamic `ttwid` cookie.
    ///
    /// Invariant: NEVER includes `access_token` or substitutes session IDs.
    /// Invariant: NEVER includes `device_id` in the GET query string (device_id belongs in protobuf headers).
    pub fn build_gateway_url(&self) -> Result<String, EngineError> {
        if let Some(ref custom) = self.custom_ws_url {
            return Ok(custom.clone());
        }

        let _session_id = self
            .session
            .get_cookie("sessionid")
            .or_else(|| self.session.get_cookie("sessionid_ss"))
            .ok_or_else(|| {
                EngineError::MissingSessionContext(
                    "Missing 'sessionid' or 'sessionid_ss' cookie required for WebSocket gateway connection".to_string(),
                )
            })?;

        let ttwid = self.session.get_cookie("ttwid").ok_or_else(|| {
            EngineError::MissingSessionContext(
                "Missing required 'ttwid' cookie for WebSocket gateway connection".to_string(),
            )
        })?;

        let normalized_ttwid = normalize_ttwid(ttwid)?;

        let mut url = url::Url::parse(Self::DEFAULT_WS_URL).map_err(|e| {
            EngineError::Internal(format!("Invalid base WebSocket gateway URL: {e}"))
        })?;

        url.query_pairs_mut()
            .append_pair("aid", Self::AID)
            .append_pair("fpid", Self::FPID)
            .append_pair("access_key", Self::IM_ACCESS_KEY)
            .append_pair("device_platform", Self::DEVICE_PLATFORM)
            .append_pair("ttwid", &normalized_ttwid);

        Ok(url.to_string())
    }

    /// Executes the complete WebSocket send transaction and awaits correlated server ACK.
    pub async fn send_video_card(
        &self,
        params: &VideoCardSendParams<'_>,
        device_id: &str,
    ) -> Result<AckVerification, EngineError> {
        if device_id.trim().is_empty() {
            return Err(EngineError::MissingSessionContext(
                "Missing required 'device_id' in session context or arguments".to_string(),
            ));
        }

        let seq_id = next_sequence_id();
        let client_message_id = uuid::Uuid::new_v4().to_string();

        let frame =
            build_video_card_frame(params, self.session, device_id, seq_id, &client_message_id)?;
        let wire_bytes = frame.encode();

        let ws_url = self.build_gateway_url()?;

        // Build WebSocket connection request with headers
        let mut req =
            ws_url
                .clone()
                .into_client_request()
                .map_err(|e| EngineError::TransportFailure {
                    category: TransportFailureCategory::DnsOrConnectFailure,
                    error: format!("Failed to create client WebSocket request: {e}"),
                })?;

        let cookie_str = self.session.cookie_header_value();
        if !cookie_str.is_empty() {
            if let Ok(hv) = tokio_tungstenite::tungstenite::http::HeaderValue::from_str(&cookie_str)
            {
                req.headers_mut().insert("Cookie", hv);
            }
        }
        if let Ok(hv) =
            tokio_tungstenite::tungstenite::http::HeaderValue::from_str(&self.session.user_agent)
        {
            req.headers_mut().insert("User-Agent", hv);
        }
        req.headers_mut().insert(
            "Origin",
            tokio_tungstenite::tungstenite::http::HeaderValue::from_static(
                "https://www.tiktok.com",
            ),
        );
        req.headers_mut().insert(
            "Sec-WebSocket-Protocol",
            tokio_tungstenite::tungstenite::http::HeaderValue::from_static(
                Self::SEC_WEBSOCKET_PROTOCOL,
            ),
        );

        info!(
            "Connecting to TikTok WebSocket gateway at {} (seq_id: {}, client_msg_id: {})",
            ws_url.split('?').next().unwrap_or(&ws_url),
            seq_id,
            client_message_id
        );

        let (mut ws_stream, _) = connect_async(req).await.map_err(|e| {
            let err_str = e.to_string();
            let category = if err_str.contains("refused") {
                TransportFailureCategory::ConnectionRefused
            } else if err_str.contains("certificate")
                || err_str.contains("tls")
                || err_str.contains("handshake")
            {
                TransportFailureCategory::TlsHandshakeFailure
            } else {
                TransportFailureCategory::DnsOrConnectFailure
            };
            EngineError::TransportFailure {
                category,
                error: format!("WebSocket connection failed: {e}"),
            }
        })?;

        // Dispatch binary mutation frame
        info!(
            "Dispatching binary Frontier frame ({} bytes) over WebSocket",
            wire_bytes.len()
        );
        ws_stream
            .send(Message::Binary(wire_bytes.into()))
            .await
            .map_err(|e| EngineError::TransportFailure {
                category: TransportFailureCategory::RequestBodyWriteFailure,
                error: format!("Failed to write binary frame to WebSocket: {e}"),
            })?;

        // Await correlated server ACK within bounded timeout window
        let deadline = tokio::time::Instant::now() + self.timeout_duration;

        loop {
            let remaining = deadline.saturating_duration_since(tokio::time::Instant::now());
            if remaining.is_zero() {
                warn!(
                    "WebSocket ACK wait timed out after {:?}",
                    self.timeout_duration
                );
                return Err(EngineError::TransportFailure {
                    category: TransportFailureCategory::ResponseTimeout,
                    error: format!(
                        "Timed out waiting for server ACK after {:?}",
                        self.timeout_duration
                    ),
                });
            }

            match tokio::time::timeout(remaining, ws_stream.next()).await {
                Ok(Some(Ok(msg))) => match msg {
                    Message::Binary(bytes) => {
                        debug!("Received binary WebSocket frame: {} bytes", bytes.len());
                        if let Ok(ack_frame) = FrontierFrame::decode(&bytes) {
                            if ack_frame.seq_id == seq_id {
                                info!(
                                    "Correlated matching ACK frame (seq_id: {}, payload: {} bytes)",
                                    seq_id,
                                    ack_frame.payload.len()
                                );
                                let verification =
                                    verify_ack(seq_id, &client_message_id, &ack_frame)?;
                                // Graceful close
                                let _ = ws_stream.close(None).await;
                                return Ok(verification);
                            } else {
                                debug!(
                                    "Ignoring incoming frame with different sequence ID {} (expected {})",
                                    ack_frame.seq_id, seq_id
                                );
                            }
                        }
                    }
                    Message::Ping(ping_data) => {
                        debug!("Received WebSocket ping, sending pong");
                        let _ = ws_stream.send(Message::Pong(ping_data)).await;
                    }
                    Message::Close(reason) => {
                        warn!("WebSocket closed by remote peer: {:?}", reason);
                        return Err(EngineError::TransportFailure {
                            category: TransportFailureCategory::ConnectionReset,
                            error: format!("WebSocket closed by server: {:?}", reason),
                        });
                    }
                    _ => {}
                },
                Ok(Some(Err(e))) => {
                    warn!("WebSocket stream error while awaiting ACK: {e}");
                    return Err(EngineError::TransportFailure {
                        category: TransportFailureCategory::ConnectionReset,
                        error: format!("WebSocket stream error: {e}"),
                    });
                }
                Ok(None) => {
                    warn!("WebSocket stream ended unexpectedly (EOF)");
                    return Err(EngineError::TransportFailure {
                        category: TransportFailureCategory::ConnectionReset,
                        error: "WebSocket stream ended unexpectedly without ACK".to_string(),
                    });
                }
                Err(_) => {
                    // Timeout hit
                    return Err(EngineError::TransportFailure {
                        category: TransportFailureCategory::ResponseTimeout,
                        error: format!(
                            "Timed out waiting for server ACK after {:?}",
                            self.timeout_duration
                        ),
                    });
                }
            }
        }
    }

    /// Dedicated, non-mutating WebSocket handshake validator.
    ///
    /// Validates the HTTP Upgrade negotiation to the TikTok Frontier gateway
    /// without sending any application mutation frames (never constructs Service 609,
    /// never serializes Frontier method 10004). Immediately closes the socket cleanly.
    ///
    /// Handshake validation requires only the HTTP Upgrade session context (session cookies and ttwid).
    /// Does NOT require device_id (device_id is only needed for message frame serialization).
    pub async fn check_handshake(&self) -> HandshakeValidationResult {
        let start_time = std::time::Instant::now();

        // 1. Session Context Validation (session cookies and ttwid)
        let _session_id = match self
            .session
            .get_cookie("sessionid")
            .or_else(|| self.session.get_cookie("sessionid_ss"))
        {
            Some(s) if !s.trim().is_empty() => s,
            _ => {
                return HandshakeValidationResult::failure(
                    ws_error_codes::MISSING_SESSION_CONTEXT,
                    "Missing required 'sessionid' or 'sessionid_ss' cookie for WebSocket gateway connection".to_string(),
                    String::new(),
                    0,
                    0,
                );
            }
        };

        if self.session.get_cookie("ttwid").is_none() && self.custom_ws_url.is_none() {
            return HandshakeValidationResult::failure(
                ws_error_codes::MISSING_SESSION_CONTEXT,
                "Missing required 'ttwid' cookie for WebSocket gateway connection".to_string(),
                String::new(),
                0,
                0,
            );
        }

        // 2. Build and sanitize gateway URL
        let gateway_url = match self.build_gateway_url() {
            Ok(u) => u,
            Err(e) => {
                return HandshakeValidationResult::failure(
                    ws_error_codes::MISSING_SESSION_CONTEXT,
                    format!("Failed to build gateway URL: {e}"),
                    String::new(),
                    0,
                    0,
                );
            }
        };
        let sanitized_url = sanitize_gateway_url(&gateway_url);

        // 3. Construct HTTP Upgrade request
        let mut req = match gateway_url.into_client_request() {
            Ok(r) => r,
            Err(e) => {
                let latency_ms = start_time.elapsed().as_millis() as u64;
                return HandshakeValidationResult::failure(
                    ws_error_codes::CONNECTION_FAILURE,
                    format!("Failed to construct WebSocket upgrade request: {e}"),
                    sanitized_url,
                    0,
                    latency_ms,
                );
            }
        };

        let cookie_str = self.session.cookie_header_value();
        if !cookie_str.is_empty() {
            if let Ok(hv) = tokio_tungstenite::tungstenite::http::HeaderValue::from_str(&cookie_str)
            {
                req.headers_mut().insert("Cookie", hv);
            }
        }
        if let Ok(hv) =
            tokio_tungstenite::tungstenite::http::HeaderValue::from_str(&self.session.user_agent)
        {
            req.headers_mut().insert("User-Agent", hv);
        }
        req.headers_mut().insert(
            "Origin",
            tokio_tungstenite::tungstenite::http::HeaderValue::from_static(
                "https://www.tiktok.com",
            ),
        );
        req.headers_mut().insert(
            "Sec-WebSocket-Protocol",
            tokio_tungstenite::tungstenite::http::HeaderValue::from_static(
                Self::SEC_WEBSOCKET_PROTOCOL,
            ),
        );

        info!(
            "Initiating isolated WebSocket handshake validation to {} (timeout: {:?})",
            sanitized_url, self.timeout_duration
        );

        // 4. Perform WebSocket connection and Upgrade negotiation with bounded timeout
        match tokio::time::timeout(self.timeout_duration, connect_async(req)).await {
            Err(_) => {
                let latency_ms = start_time.elapsed().as_millis() as u64;
                warn!(
                    "WebSocket handshake timed out after {:?} ({}ms)",
                    self.timeout_duration, latency_ms
                );
                HandshakeValidationResult::failure(
                    ws_error_codes::WEBSOCKET_TIMEOUT,
                    format!(
                        "WebSocket handshake timed out after {:?}",
                        self.timeout_duration
                    ),
                    sanitized_url,
                    0,
                    latency_ms,
                )
            }
            Ok(Err(tungstenite_err)) => {
                let latency_ms = start_time.elapsed().as_millis() as u64;
                match tungstenite_err {
                    tokio_tungstenite::tungstenite::Error::Http(response) => {
                        let status = response.status().as_u16();
                        warn!(
                            "WebSocket upgrade rejected with HTTP {} after {}ms",
                            status, latency_ms
                        );
                        let response_headers = sanitize_headers(response.headers());
                        let subprotocol = response
                            .headers()
                            .get("sec-websocket-protocol")
                            .and_then(|h| h.to_str().ok())
                            .map(|s| s.to_string());

                        HandshakeValidationResult {
                            success: false,
                            http_status: status,
                            gateway_url: sanitized_url,
                            response_headers,
                            subprotocol,
                            latency_ms,
                            error_code: Some(
                                ws_error_codes::WEBSOCKET_UPGRADE_REJECTED.to_string(),
                            ),
                            error_message: Some(format!(
                                "WebSocket upgrade rejected by server with HTTP status {status}"
                            )),
                        }
                    }
                    tokio_tungstenite::tungstenite::Error::Tls(tls_err) => {
                        warn!("TLS failure during WebSocket handshake: {tls_err}");
                        HandshakeValidationResult::failure(
                            ws_error_codes::TLS_FAILURE,
                            format!("TLS handshake failure: {tls_err}"),
                            sanitized_url,
                            0,
                            latency_ms,
                        )
                    }
                    other => {
                        let err_str = other.to_string();
                        let (code, msg) = if err_str.contains("certificate")
                            || err_str.contains("handshake")
                            || err_str.contains("tls")
                            || err_str.contains("ssl")
                        {
                            (
                                ws_error_codes::TLS_FAILURE,
                                format!("TLS handshake failure: {err_str}"),
                            )
                        } else {
                            (
                                ws_error_codes::CONNECTION_FAILURE,
                                format!("WebSocket connection failure: {err_str}"),
                            )
                        };
                        warn!("WebSocket connection failure: {msg}");
                        HandshakeValidationResult::failure(code, msg, sanitized_url, 0, latency_ms)
                    }
                }
            }
            Ok(Ok((mut ws_stream, response))) => {
                let latency_ms = start_time.elapsed().as_millis() as u64;
                let status = response.status().as_u16();
                info!(
                    "WebSocket handshake successfully established HTTP 101 Switching Protocols in {}ms",
                    latency_ms
                );

                let response_headers = sanitize_headers(response.headers());
                let subprotocol = response
                    .headers()
                    .get("sec-websocket-protocol")
                    .and_then(|h| h.to_str().ok())
                    .map(|s| s.to_string());

                // Immediately close the WebSocket cleanly without transmitting any application frames
                let _ = ws_stream.close(None).await;

                HandshakeValidationResult {
                    success: true,
                    http_status: status,
                    gateway_url: sanitized_url,
                    response_headers,
                    subprotocol,
                    latency_ms,
                    error_code: None,
                    error_message: None,
                }
            }
        }
    }
}

/// Sanitizes a WebSocket gateway URL for logging and telemetry by redacting sensitive query values.
pub fn sanitize_gateway_url(url: &str) -> String {
    if let Some((base, query)) = url.split_once('?') {
        let sanitized_params: Vec<String> = query
            .split('&')
            .map(|pair| {
                if let Some((k, _)) = pair.split_once('=') {
                    let k_lower = k.to_lowercase();
                    if k_lower.contains("token")
                        || k_lower.contains("session")
                        || k_lower.contains("secret")
                        || k_lower.contains("cookie")
                        || k_lower == "ttwid"
                    {
                        format!("{k}=[REDACTED]")
                    } else {
                        pair.to_string()
                    }
                } else {
                    pair.to_string()
                }
            })
            .collect();
        format!("{}?{}", base, sanitized_params.join("&"))
    } else {
        url.to_string()
    }
}

/// Sanitizes response headers by redacting sensitive authentication and cookie headers.
pub fn sanitize_headers(
    headers: &tokio_tungstenite::tungstenite::http::HeaderMap,
) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for (name, value) in headers {
        let name_str = name.as_str();
        let name_lower = name_str.to_lowercase();
        let val_str = if name_lower.contains("cookie")
            || name_lower.contains("auth")
            || name_lower.contains("token")
            || name_lower.contains("secret")
        {
            "[REDACTED]".to_string()
        } else {
            value.to_str().unwrap_or("").to_string()
        };
        map.insert(name_str.to_string(), val_str);
    }
    map
}
