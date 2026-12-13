use crate::account::AccountClient;
use crate::ack::AckVerification;
use crate::conversation::ConversationClient;
use crate::proto::{decode_send_message_response, encode_send_video_message_request};
use crate::recipient::RecipientResolver;
use crate::streak::StreakClient;
use crate::transport::Transport;
use crate::types::{
    AccountInfo, DeliveryStatus, EngineError, ImMessage, RecipientProfile, SendExecutionResult,
    StreakInfo, TransportFailureCategory,
};
use crate::websocket::{VideoCardSendParams, WebSocketSender};
use std::future::Future;
use std::pin::Pin;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tracing::{info, warn};

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

pub trait DeliveryServices: Send + Sync {
    fn get_account_info(&self) -> BoxFuture<'_, Result<AccountInfo, String>>;
    fn resolve_recipient(
        &self,
        target_username: &str,
        candidate_uids: &[String],
    ) -> BoxFuture<'_, Result<RecipientProfile, String>>;
    fn get_streak_for_conversation(
        &self,
        conversation_id: &str,
    ) -> BoxFuture<'_, Result<Option<StreakInfo>, String>>;
    fn resolve_device_id(&self, explicit_device_id: Option<&str>) -> Option<String>;
    fn post_proto(
        &self,
        url: &str,
        payload: Vec<u8>,
    ) -> BoxFuture<'_, Result<(reqwest::StatusCode, Vec<u8>), EngineError>>;
    fn get_messages(
        &self,
        conv_id: Option<&str>,
        cursor: u64,
        limit: u32,
    ) -> BoxFuture<'_, Result<Vec<ImMessage>, String>>;
}

pub trait WebSocketDispatcher: Send + Sync {
    fn send_video_card<'b>(
        &'b self,
        params: &'b VideoCardSendParams<'_>,
        device_id: &'b str,
    ) -> BoxFuture<'b, Result<AckVerification, EngineError>>;
}

pub struct DefaultDeliveryServices<'a> {
    transport: &'a Transport,
}

impl<'a> DefaultDeliveryServices<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }
}

impl<'a> DeliveryServices for DefaultDeliveryServices<'a> {
    fn get_account_info(&self) -> BoxFuture<'_, Result<AccountInfo, String>> {
        Box::pin(async move {
            let client = AccountClient::new(self.transport);
            client.get_account_info().await.map_err(|e| e.to_string())
        })
    }

    fn resolve_recipient(
        &self,
        target_username: &str,
        candidate_uids: &[String],
    ) -> BoxFuture<'_, Result<RecipientProfile, String>> {
        let username = target_username.to_string();
        let uids = candidate_uids.to_vec();
        Box::pin(async move {
            let resolver = RecipientResolver::new(self.transport);
            resolver
                .resolve_target(&username, &uids)
                .await
                .map_err(|e| e.to_string())
        })
    }

    fn get_streak_for_conversation(
        &self,
        conversation_id: &str,
    ) -> BoxFuture<'_, Result<Option<StreakInfo>, String>> {
        let cid = conversation_id.to_string();
        Box::pin(async move {
            let streak_client = StreakClient::new(self.transport);
            streak_client
                .get_streak_for_conversation(&cid)
                .await
                .map_err(|e| e.to_string())
        })
    }

    fn resolve_device_id(&self, explicit_device_id: Option<&str>) -> Option<String> {
        self.transport
            .session()
            .resolve_device_id(explicit_device_id)
    }

    fn post_proto(
        &self,
        url: &str,
        payload: Vec<u8>,
    ) -> BoxFuture<'_, Result<(reqwest::StatusCode, Vec<u8>), EngineError>> {
        let url_str = url.to_string();
        Box::pin(async move { self.transport.post_proto(&url_str, payload, None).await })
    }

    fn get_messages(
        &self,
        conv_id: Option<&str>,
        cursor: u64,
        limit: u32,
    ) -> BoxFuture<'_, Result<Vec<ImMessage>, String>> {
        let cid = conv_id.map(|s| s.to_string());
        Box::pin(async move {
            let conv_client = ConversationClient::new(self.transport);
            conv_client
                .get_messages(cid.as_deref(), cursor, limit)
                .await
                .map_err(|e| e.to_string())
        })
    }
}

pub struct DefaultWebSocketDispatcher<'a> {
    transport: &'a Transport,
}

impl<'a> DefaultWebSocketDispatcher<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }
}

impl<'s> WebSocketDispatcher for DefaultWebSocketDispatcher<'s> {
    fn send_video_card<'b>(
        &'b self,
        params: &'b VideoCardSendParams<'_>,
        device_id: &'b str,
    ) -> BoxFuture<'b, Result<AckVerification, EngineError>> {
        Box::pin(async move {
            let ws_sender = WebSocketSender::new(self.transport.session());
            ws_sender.send_video_card(params, device_id).await
        })
    }
}

pub struct DeliveryEngine<'a> {
    services: Box<dyn DeliveryServices + 'a>,
    ws_dispatcher: Box<dyn WebSocketDispatcher + 'a>,
}

impl<'a> DeliveryEngine<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self {
            services: Box::new(DefaultDeliveryServices::new(transport)),
            ws_dispatcher: Box::new(DefaultWebSocketDispatcher::new(transport)),
        }
    }

    pub fn new_with_services_and_dispatcher(
        services: Box<dyn DeliveryServices + 'a>,
        ws_dispatcher: Box<dyn WebSocketDispatcher + 'a>,
    ) -> Self {
        Self {
            services,
            ws_dispatcher,
        }
    }

    pub async fn execute_send(
        &self,
        target_username: &str,
        candidate_uids: &[String],
        video_item_id: &str,
        author_name: &str,
        video_title: &str,
        dry_run: bool,
    ) -> SendExecutionResult {
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;

        let client_message_id = uuid::Uuid::new_v4().to_string();

        let trimmed_video_id = video_item_id.trim();
        if trimmed_video_id.is_empty()
            || !trimmed_video_id.chars().all(|c| c.is_ascii_digit())
            || trimmed_video_id.contains("photo")
        {
            let reason = if trimmed_video_id.contains("photo") {
                format!("PHOTO_UNSUPPORTED: '{trimmed_video_id}' is a photo post; only standard videos are supported for Video Card delivery")
            } else {
                format!(
                    "UNKNOWN_CONTENT_TYPE: Invalid non-numeric video_item_id '{trimmed_video_id}'"
                )
            };
            warn!("Pre-send content validation rejected: {reason}");
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid: String::new(),
                status: DeliveryStatus::ConfirmedNotSent,
                client_message_id,
                server_message_id: None,
                timestamp_ms: now_ms,
                detail: format!("Pre-send content validation rejected: {reason}"),
            };
        }

        // 1. Session & Account Validation
        let account_info = match self.services.get_account_info().await {
            Ok(info) => info,
            Err(e) => {
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid: String::new(),
                    status: DeliveryStatus::ConfirmedNotSent,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: now_ms,
                    detail: format!("Pre-send session check failed: {e}"),
                };
            }
        };

        let current_uid = account_info.user_id;

        // 2. Authoritative Recipient Resolution
        let recipient_profile = match self
            .services
            .resolve_recipient(target_username, candidate_uids)
            .await
        {
            Ok(p) => p,
            Err(e) => {
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid: String::new(),
                    status: DeliveryStatus::ConfirmedNotSent,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: now_ms,
                    detail: format!("Recipient resolution failed: {e}"),
                };
            }
        };

        let recipient_uid = recipient_profile.user_id;
        let conv_id = ConversationClient::build_conversation_id(&current_uid, &recipient_uid);

        // 3. Optional Streak Status Pre-check
        if let Ok(Some(streak)) = self.services.get_streak_for_conversation(&conv_id).await {
            // Check if streak was already updated within the last 12 hours
            let twelve_hours_ms = 12 * 3600 * 1000;
            if streak.update_timestamp_ms > 0
                && now_ms > streak.update_timestamp_ms
                && (now_ms - streak.update_timestamp_ms) < twelve_hours_ms
                && streak.is_active
            {
                info!(
                    "Streak for {} ({conv_id}) is active (count={}) and already updated recently. Status: SKIPPED",
                    target_username, streak.streak_count
                );
                // If caller requested send, we proceed unless dry_run
            }
        }

        if dry_run {
            info!("Dry-run mode active. Skipping actual HTTP message submission.");
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid,
                status: DeliveryStatus::Skipped,
                client_message_id,
                server_message_id: None,
                timestamp_ms: now_ms,
                detail: "Dry-run send skipped actual HTTP mutation".to_string(),
            };
        }

        // 4. Formulate & Dispatch Protobuf Mutation
        let payload = encode_send_video_message_request(
            &conv_id,
            &client_message_id,
            video_item_id,
            author_name,
            video_title,
        );

        let send_url = "https://im-api-sg.tiktok.com/v1/message/send";
        let pre_send_time = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;

        info!(
            "Dispatching HTTP send request to {} (conv: {}, client_msg_id: {})",
            target_username, conv_id, client_message_id
        );

        let post_result = self.services.post_proto(send_url, payload).await;

        let (status_code, resp_bytes) = match post_result {
            Ok(res) => res,
            Err(e) => {
                let category = e
                    .transport_category()
                    .unwrap_or(TransportFailureCategory::AmbiguousNetworkError);
                let status = category.to_delivery_status();
                warn!(
                    "HTTP send request failed: {e} [Category: {category:?}, DeliveryStatus: {status}]"
                );
                let detail = format!("HTTP transport failure ({category:?}): {e}");
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid,
                    status,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: pre_send_time,
                    detail,
                };
            }
        };

        if !status_code.is_success() {
            warn!("HTTP send responded with error status: {status_code}");
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid,
                status: DeliveryStatus::ConfirmedNotSent,
                client_message_id,
                server_message_id: None,
                timestamp_ms: pre_send_time,
                detail: format!("HTTP send rejected with status {status_code}"),
            };
        }

        // 4. Parse immediate response body
        let decoded_res = decode_send_message_response(&resp_bytes);
        let mut direct_server_msg_id = None;

        match decoded_res {
            Ok(ref r) => {
                if r.is_explicit_error() {
                    let err_desc = r
                        .error_msg
                        .as_deref()
                        .or(r.check_message.as_deref())
                        .unwrap_or("API returned error status");
                    let code = r
                        .status_code
                        .or(r.check_code.map(|c| c as u32))
                        .unwrap_or(0);
                    warn!("TikTok send rejected by API: code {code}, {err_desc}");
                    return SendExecutionResult {
                        recipient_username: target_username.to_string(),
                        recipient_uid,
                        status: DeliveryStatus::ConfirmedNotSent,
                        client_message_id,
                        server_message_id: None,
                        timestamp_ms: pre_send_time,
                        detail: format!("TikTok API rejected submission: code {code} ({err_desc})"),
                    };
                }

                if r.is_plausible_acknowledgement(&client_message_id) {
                    if let Some(smid) = r.server_message_id {
                        info!("Plausible server acknowledgement received: server_message_id {smid} (awaiting history confirmation)");
                        direct_server_msg_id = Some(smid);
                    }
                } else {
                    info!("Send response did not establish plausible server acknowledgement; relying on history reconciliation");
                }
            }
            Err(ref e) => {
                warn!("Send response body could not be decoded as protobuf/JSON: {e}; relying on history reconciliation");
            }
        }

        // 5. Post-Submission Reconciliation (VERIFYING state)
        // Request was sent! We MUST NOT auto-retry if verification fails.
        info!(
            "HTTP request submitted. Reconciling delivery in conversation history for {}...",
            target_username
        );

        let sender_uid_num = current_uid.parse::<u64>().unwrap_or(0);

        // Poll history up to 4 times with backoff (500ms, 1000ms, 1500ms, 2000ms = 5.0s total)
        for attempt in 1..=4 {
            tokio::time::sleep(Duration::from_millis(attempt * 500)).await;

            match self.services.get_messages(Some(&conv_id), 0, 15).await {
                Ok(messages) => {
                    let verified_msg = ConversationClient::find_verified_message(
                        &messages,
                        &client_message_id,
                        sender_uid_num,
                        pre_send_time.saturating_sub(5000),
                    )
                    .or_else(|| {
                        if let Some(smid) = direct_server_msg_id {
                            messages.iter().find(|m| {
                                m.server_message_id == smid
                                    && (sender_uid_num == 0 || m.sender_uid == sender_uid_num)
                            })
                        } else {
                            None
                        }
                    });

                    if let Some(msg) = verified_msg {
                        info!(
                            "Delivery VERIFIED! Server Message ID: {}",
                            msg.server_message_id
                        );
                        return SendExecutionResult {
                            recipient_username: target_username.to_string(),
                            recipient_uid,
                            status: DeliveryStatus::Verified,
                            client_message_id,
                            server_message_id: Some(msg.server_message_id),
                            timestamp_ms: msg.create_time_ms,
                            detail: "Message verified in conversation history".to_string(),
                        };
                    }
                }
                Err(e) => {
                    warn!("Reconciliation poll {attempt}/4 error: {e}");
                }
            }
        }

        // If history polling did not observe the message:
        // Do NOT treat an unconfirmed server acknowledgement as definitive delivery!
        if let Some(smid) = direct_server_msg_id {
            warn!(
                "Message submission was acknowledged by server (server_message_id: {smid}), but not observed in conversation history within poll window. Status: ACKNOWLEDGED_UNCONFIRMED (fail-closed, no retry permitted)."
            );
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid,
                status: DeliveryStatus::AcknowledgedUnconfirmed,
                client_message_id,
                server_message_id: Some(smid),
                timestamp_ms: pre_send_time,
                detail: format!(
                    "Server acknowledged submission (server_message_id: {smid}), but delivery unconfirmed in conversation history"
                ),
            };
        }

        // If neither confirmed: FAIL CLOSED: Report UNCONFIRMED. Never retry!
        warn!(
            "Delivery could not be confirmed in conversation history or send response. Status: UNCONFIRMED (no retry permitted)."
        );

        SendExecutionResult {
            recipient_username: target_username.to_string(),
            recipient_uid,
            status: DeliveryStatus::Unconfirmed,
            client_message_id,
            server_message_id: None,
            timestamp_ms: pre_send_time,
            detail: "HTTP send acknowledged by edge gateway but message not verified in conversation history"
                .to_string(),
        }
    }

    /// Executes Native TikTok Video Card dispatch using WebSocket transport and correlates ACK.
    #[allow(clippy::too_many_arguments)]
    pub async fn execute_send_ws(
        &self,
        target_username: &str,
        candidate_uids: &[String],
        video_item_id: &str,
        author_uid: &str,
        author_sec_uid: &str,
        author_name: &str,
        thumb_url: &str,
        cover_url: &str,
        cover_width: Option<u32>,
        cover_height: Option<u32>,
        conversation_short_id: Option<u64>,
        explicit_device_id: Option<&str>,
        dry_run: bool,
    ) -> SendExecutionResult {
        let now_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;

        let client_message_id = uuid::Uuid::new_v4().to_string();

        let trimmed_video_id = video_item_id.trim();
        if trimmed_video_id.is_empty()
            || !trimmed_video_id.chars().all(|c| c.is_ascii_digit())
            || trimmed_video_id.contains("photo")
        {
            let reason = if trimmed_video_id.contains("photo") {
                format!("PHOTO_UNSUPPORTED: '{trimmed_video_id}' is a photo post; only standard videos are supported for Video Card delivery")
            } else {
                format!(
                    "UNKNOWN_CONTENT_TYPE: Invalid non-numeric video_item_id '{trimmed_video_id}'"
                )
            };
            warn!("Pre-send content validation rejected: {reason}");
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid: String::new(),
                status: DeliveryStatus::ConfirmedNotSent,
                client_message_id,
                server_message_id: None,
                timestamp_ms: now_ms,
                detail: format!("Pre-send content validation rejected: {reason}"),
            };
        }

        // 1. Session & Account Validation
        let account_info = match self.services.get_account_info().await {
            Ok(info) => info,
            Err(e) => {
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid: String::new(),
                    status: DeliveryStatus::ConfirmedNotSent,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: now_ms,
                    detail: format!("Pre-send session check failed: {e}"),
                };
            }
        };

        let current_uid = account_info.user_id;

        // 2. Authoritative Recipient Resolution
        let recipient_profile = match self
            .services
            .resolve_recipient(target_username, candidate_uids)
            .await
        {
            Ok(p) => p,
            Err(e) => {
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid: String::new(),
                    status: DeliveryStatus::ConfirmedNotSent,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: now_ms,
                    detail: format!("Recipient resolution failed: {e}"),
                };
            }
        };

        let recipient_uid = recipient_profile.user_id;
        let conv_id = ConversationClient::build_conversation_id(&current_uid, &recipient_uid);

        // 3. Optional Streak Status Pre-check
        if let Ok(Some(streak)) = self.services.get_streak_for_conversation(&conv_id).await {
            let twelve_hours_ms = 12 * 3600 * 1000;
            if streak.update_timestamp_ms > 0
                && now_ms > streak.update_timestamp_ms
                && (now_ms - streak.update_timestamp_ms) < twelve_hours_ms
                && streak.is_active
            {
                info!(
                    "Streak for {} ({conv_id}) is active (count={}) and already updated recently. Status: SKIPPED",
                    target_username, streak.streak_count
                );
            }
        }

        // 4. Formulate & Dispatch Native WebSocket Mutation
        let resolved_device_id = self.services.resolve_device_id(explicit_device_id);
        let device_id = match resolved_device_id {
            Some(ref did) if !did.trim().is_empty() => did.trim().to_string(),
            _ => {
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid,
                    status: DeliveryStatus::ConfirmedNotSent,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: now_ms,
                    detail: "MISSING_SESSION_CONTEXT: Missing required 'device_id' in session context or arguments".to_string(),
                };
            }
        };

        if dry_run {
            info!("Dry-run mode active. Skipping actual WebSocket message submission.");
            return SendExecutionResult {
                recipient_username: target_username.to_string(),
                recipient_uid,
                status: DeliveryStatus::Skipped,
                client_message_id,
                server_message_id: None,
                timestamp_ms: now_ms,
                detail: "Dry-run send skipped actual WebSocket mutation".to_string(),
            };
        }

        let params = VideoCardSendParams {
            recipient_uid: &recipient_uid,
            sender_uid: &current_uid,
            conversation_short_id: conversation_short_id.unwrap_or(0),
            item_id: video_item_id,
            author_uid,
            author_sec_uid,
            author_name,
            thumb_url,
            cover_url,
            cover_width,
            cover_height,
        };

        let pre_send_micros = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_micros() as u64;
        let pre_send_time = pre_send_micros / 1000;
        let cursor_anchor = pre_send_micros.saturating_sub(60_000_000); // 60-second pre-send overlap

        info!(
            "Dispatching WebSocket send request to {} (conv: {}, item_id: {})",
            target_username, conv_id, video_item_id
        );

        let ack_verif = match self
            .ws_dispatcher
            .send_video_card(&params, &device_id)
            .await
        {
            Ok(v) => v,
            Err(e) => {
                let category = e
                    .transport_category()
                    .unwrap_or(TransportFailureCategory::AmbiguousNetworkError);
                let status = category.to_delivery_status();
                warn!(
                    "WebSocket send failed: {e} [Category: {category:?}, DeliveryStatus: {status}]"
                );
                return SendExecutionResult {
                    recipient_username: target_username.to_string(),
                    recipient_uid,
                    status,
                    client_message_id,
                    server_message_id: None,
                    timestamp_ms: pre_send_time,
                    detail: format!("WebSocket transport failure ({category:?}): {e}"),
                };
            }
        };

        let direct_server_msg_id = ack_verif.server_message_id;
        let final_client_msg_id = ack_verif.client_message_id;

        info!(
            "Server ACK received over WebSocket: server_message_id {} (awaiting history confirmation)",
            direct_server_msg_id
        );

        // 5. Post-Submission Reconciliation (VERIFYING state)
        let sender_uid_num = current_uid.parse::<u64>().unwrap_or(0);

        for attempt in 1..=4 {
            tokio::time::sleep(Duration::from_millis(attempt * 500)).await;

            match self
                .services
                .get_messages(Some(&conv_id), cursor_anchor, 20)
                .await
            {
                Ok(messages) => {
                    let verified_msg = messages.iter().find(|m| {
                        // 1. Authoritative identifier match (server_message_id or client_message_id)
                        let smid_match = m.server_message_id == direct_server_msg_id;
                        let client_match = if let Some(ref cmid) = m.client_message_id {
                            cmid.eq_ignore_ascii_case(&final_client_msg_id)
                        } else {
                            false
                        };
                        if !smid_match && !client_match {
                            return false;
                        }

                        // 2. Exact conversation ID
                        if m.conversation_id != conv_id {
                            return false;
                        }

                        // 3. Expected sender UID
                        if sender_uid_num != 0 && m.sender_uid != sender_uid_num {
                            return false;
                        }

                        // 4. Message type 8 (Video Card)
                        if m.message_type != 8 {
                            return false;
                        }

                        // 5. aweType: 800 and itemId match in payload
                        if let Ok(val) = serde_json::from_str::<serde_json::Value>(&m.content) {
                            let awe_type = val.get("aweType").and_then(|x| x.as_u64());
                            if awe_type != Some(800) {
                                return false;
                            }
                            if let Some(item_id) = val.get("itemId").and_then(|x| x.as_str()) {
                                if item_id != video_item_id {
                                    return false;
                                }
                            }
                        }

                        // 6. Relevant send-time window
                        if m.create_time_us > 0 && m.create_time_us < cursor_anchor {
                            return false;
                        }

                        true
                    });

                    if let Some(msg) = verified_msg {
                        info!(
                            "Delivery VERIFIED! Server Message ID: {}",
                            msg.server_message_id
                        );
                        return SendExecutionResult {
                            recipient_username: target_username.to_string(),
                            recipient_uid,
                            status: DeliveryStatus::Verified,
                            client_message_id: final_client_msg_id,
                            server_message_id: Some(msg.server_message_id),
                            timestamp_ms: msg.create_time_ms,
                            detail: "Message verified in conversation history via WebSocket ACK and DOM sync".to_string(),
                        };
                    }
                }
                Err(e) => {
                    warn!("Reconciliation poll {attempt}/4 error: {e}");
                }
            }
        }

        // ACK was received, but message not observed in history within window:
        // Status: ACKNOWLEDGED_UNCONFIRMED (fail-closed, no retry permitted).
        warn!(
            "Message submission was acknowledged by server (server_message_id: {direct_server_msg_id}), but not observed in conversation history within poll window. Status: ACKNOWLEDGED_UNCONFIRMED (fail-closed, no retry permitted)."
        );
        SendExecutionResult {
            recipient_username: target_username.to_string(),
            recipient_uid,
            status: DeliveryStatus::AcknowledgedUnconfirmed,
            client_message_id: final_client_msg_id,
            server_message_id: Some(direct_server_msg_id),
            timestamp_ms: pre_send_time,
            detail: format!(
                "Server acknowledged submission over WebSocket (server_message_id: {direct_server_msg_id}), but delivery unconfirmed in conversation history"
            ),
        }
    }
}
