use crate::proto::{
    decode_combo_conversations_page, decode_get_by_conversation_response,
    encode_get_by_conversation_request, encode_get_by_user_combo_request,
};
use crate::recipient::RecipientResolver;
use crate::transport::Transport;
use crate::types::{DiscoveredConversation, DiscoveredRecipient, EngineError, ImMessage};
use std::collections::{HashMap, HashSet};
use tracing::{info, warn};

pub struct ConversationClient<'a> {
    transport: &'a Transport,
}

impl<'a> ConversationClient<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }

    /// Canonical 1-on-1 conversation ID format: `0:1:<smaller_uid>:<larger_uid>` or direct pair
    pub fn build_conversation_id(uid_a: &str, uid_b: &str) -> String {
        let a = uid_a.trim();
        let b = uid_b.trim();
        let (first, second) = match (a.parse::<u64>(), b.parse::<u64>()) {
            (Ok(na), Ok(nb)) => {
                if na <= nb {
                    (a, b)
                } else {
                    (b, a)
                }
            }
            _ => {
                if a <= b {
                    (a, b)
                } else {
                    (b, a)
                }
            }
        };
        format!("0:1:{first}:{second}")
    }

    /// Retrieves messages for a conversation or the global inbox.
    ///
    /// When `conversation_id` is supplied:
    /// 1. Tries the dedicated `POST /v1/message/get_by_conversation` endpoint.
    /// 2. If the dedicated endpoint fails or is unsupported by the API gateway, logs an explicit
    ///    diagnostic error and executes a bounded timestamp-anchored fallback query via `/v1/message/get_by_user_combo`.
    /// 3. Strictly filters messages by the requested `conversation_id`.
    ///
    /// When `conversation_id` is None:
    /// Queries the global inbox combo endpoint directly without filtering.
    pub async fn get_messages(
        &self,
        conversation_id: Option<&str>,
        cursor: u64,
        limit: u32,
    ) -> Result<Vec<ImMessage>, EngineError> {
        let target_limit = if limit == 0 { 20 } else { limit };

        if let Some(target_cid) = conversation_id {
            // 1. Attempt dedicated endpoint first
            let dedicated_url = "https://im-api-sg.tiktok.com/v1/message/get_by_conversation";
            let dedicated_payload =
                encode_get_by_conversation_request(target_cid, cursor, target_limit);

            let dedicated_err: Option<String> = match self
                .transport
                .post_proto(dedicated_url, dedicated_payload, None)
                .await
            {
                Ok((status, resp_bytes)) if status.is_success() => {
                    match decode_get_by_conversation_response(&resp_bytes) {
                        Ok(mut msgs) => {
                            msgs.retain(|m| m.conversation_id == target_cid);
                            if !msgs.is_empty() {
                                return Ok(msgs);
                            }
                            Some(
                                "dedicated endpoint returned 0 messages for conversation"
                                    .to_string(),
                            )
                        }
                        Err(e) => Some(format!("dedicated endpoint decode error: {e}")),
                    }
                }
                Ok((status, resp_bytes)) => {
                    let preview = String::from_utf8_lossy(&resp_bytes);
                    Some(format!(
                        "dedicated endpoint HTTP status {status}: {preview}"
                    ))
                }
                Err(e) => Some(format!("dedicated endpoint transport error: {e}")),
            };

            if let Some(ref d_err) = dedicated_err {
                warn!(
                    "Dedicated conversation endpoint /v1/message/get_by_conversation error for {target_cid}: {d_err}; falling back to timestamp-anchored get_by_user_combo"
                );
            }

            // 2. Timestamp-anchored fallback query via get_by_user_combo
            let combo_url = "https://im-api-sg.tiktok.com/v1/message/get_by_user_combo";
            let device_id = self
                .transport
                .session()
                .resolve_device_id(None)
                .unwrap_or_else(|| "7656371827538658836".to_string());

            let mut all_matched = Vec::new();
            let mut seen_smids = HashSet::new();
            let mut cur_cursor = cursor;
            let max_pages = 5;

            for _page in 1..=max_pages {
                let combo_payload = encode_get_by_user_combo_request(
                    cur_cursor,
                    50, // Request full page to maximize chances of finding conversation messages in shared inbox
                    &device_id,
                    self.transport.session(),
                );

                let (c_status, c_bytes) = self.transport.post_proto(combo_url, combo_payload, None).await
                    .map_err(|e| EngineError::Internal(format!(
                        "Failed to get messages for {target_cid}: dedicated error: {}; fallback combo error: {e}",
                        dedicated_err.as_deref().unwrap_or("none")
                    )))?;

                if !c_status.is_success() {
                    return Err(EngineError::Internal(format!(
                        "Failed to get messages for {target_cid}: dedicated error: {}; combo HTTP status {c_status}",
                        dedicated_err.as_deref().unwrap_or("none")
                    )));
                }

                let page_msgs = decode_get_by_conversation_response(&c_bytes).map_err(|e| {
                    EngineError::Internal(format!(
                        "Failed to decode fallback combo messages for {target_cid}: {e}"
                    ))
                })?;

                if page_msgs.is_empty() {
                    break;
                }

                let mut max_page_ts = cur_cursor;
                for m in page_msgs {
                    if m.create_time_us > max_page_ts {
                        max_page_ts = m.create_time_us;
                    }
                    if m.conversation_id == target_cid && seen_smids.insert(m.server_message_id) {
                        all_matched.push(m);
                    }
                }

                if all_matched.len() >= target_limit as usize {
                    all_matched.truncate(target_limit as usize);
                    break;
                }

                if max_page_ts <= cur_cursor {
                    break;
                }
                cur_cursor = max_page_ts;
            }

            return Ok(all_matched);
        }

        // Global query (conversation_id is None)
        let url = "https://im-api-sg.tiktok.com/v1/message/get_by_user_combo";
        let device_id = self
            .transport
            .session()
            .resolve_device_id(None)
            .unwrap_or_else(|| "7656371827538658836".to_string());

        let payload = encode_get_by_user_combo_request(
            cursor,
            target_limit,
            &device_id,
            self.transport.session(),
        );

        let (status, resp_bytes) = self.transport.post_proto(url, payload, None).await?;
        if !status.is_success() {
            return Err(EngineError::Internal(format!(
                "Failed to get conversation messages: HTTP status {status}"
            )));
        }

        let messages = decode_get_by_conversation_response(&resp_bytes)?;
        Ok(messages)
    }

    /// Retrieves a single page of active DM conversations from `/v1/message/get_by_user_combo`.
    pub async fn get_conversations_page(
        &self,
        cursor: u64,
        limit: u32,
    ) -> Result<crate::proto::ComboConversationsPage, EngineError> {
        let url = "https://im-api-sg.tiktok.com/v1/message/get_by_user_combo";
        let device_id = self
            .transport
            .session()
            .resolve_device_id(None)
            .unwrap_or_else(|| "7656371827538658836".to_string());

        let payload =
            encode_get_by_user_combo_request(cursor, limit, &device_id, self.transport.session());

        let mut attempts = 0;
        let (status, resp_bytes) = loop {
            attempts += 1;
            match self.transport.post_proto(url, payload.clone(), None).await {
                Ok(res) => break res,
                Err(e) if attempts < 3 => {
                    warn!("get_conversations_page attempt {attempts} failed ({e}), retrying...");
                    tokio::time::sleep(tokio::time::Duration::from_millis(500)).await;
                }
                Err(e) => return Err(e),
            }
        };

        if !status.is_success() {
            return Err(EngineError::Internal(format!(
                "Failed to get conversations: HTTP status {status}"
            )));
        }

        let current_user_uid = self
            .transport
            .session()
            .get_cookie("uid_tt")
            .or_else(|| self.transport.session().get_cookie("user_id"))
            .and_then(|s| s.parse::<u64>().ok());

        let page = match decode_combo_conversations_page(&resp_bytes, current_user_uid) {
            Ok(p) => p,
            Err(e) => {
                let _ = std::fs::write("/tmp/failing_combo_resp.bin", &resp_bytes);
                return Err(e);
            }
        };
        Ok(page)
    }

    /// Retrieves all active 1-on-1 DM conversations with bounded multi-page pagination.
    pub async fn get_conversations(
        &self,
        cursor: u64,
        _limit: u32,
    ) -> Result<Vec<DiscoveredConversation>, EngineError> {
        let mut all_convs = Vec::new();
        let mut seen_cids = HashSet::new();
        let mut seen_cursors = HashSet::new();
        let mut cur_cursor = cursor;
        let max_pages = 250;
        let mut terminal_reason = "safety_ceiling";

        for page in 1..=max_pages {
            if !seen_cursors.insert(cur_cursor) {
                info!("Page {page}: cursor {cur_cursor} already seen (CURSOR_CYCLE), terminating pagination.");
                terminal_reason = "cursor_cycle";
                break;
            }

            let page_data = self.get_conversations_page(cur_cursor, 50).await?;
            let has_more = page_data.has_more;
            let next_cursor = page_data.next_cursor;
            let raw_count = page_data.conversations.len();
            let mut newly_discovered = 0;

            for conv in page_data.conversations {
                if !conv.participant_uid.is_empty()
                    && conv.conversation_id.starts_with("0:1:")
                    && seen_cids.insert(conv.conversation_id.clone())
                {
                    all_convs.push(conv);
                    newly_discovered += 1;
                }
            }

            info!(
                "Page {page:3}: cur_cursor={cur_cursor}, raw_convs={raw_count}, tag9={}, tag2={}, new_1on1=+{newly_discovered}, total_convs={}, has_more={has_more}, next_cursor={next_cursor}",
                page_data.tag9_count,
                page_data.tag2_count,
                all_convs.len()
            );

            if !has_more {
                terminal_reason = "has_more_false";
                info!("Page {page}: reached end of inbox (has_more=false), pagination complete.");
                break;
            }

            if next_cursor == 0 || next_cursor == cur_cursor {
                terminal_reason = "cursor_exhausted";
                info!("Page {page}: cursor stalled/exhausted (next_cursor={next_cursor}), terminating.");
                break;
            }

            cur_cursor = next_cursor;
        }

        info!("get_conversations finished: reason={terminal_reason}, total unique 1-on-1 conversations: {}", all_convs.len());
        Ok(all_convs)
    }

    /// Discovers DM recipients by querying active conversations across all pages and resolving their profile usernames/avatars.
    /// Operates without any streak API dependency, disambiguating username vs display name.
    pub async fn discover_recipients(
        &self,
        cursor: u64,
        limit: u32,
    ) -> Result<Vec<DiscoveredRecipient>, EngineError> {
        let conversations = self.get_conversations(cursor, limit).await?;
        if conversations.is_empty() {
            return Ok(Vec::new());
        }

        let mut peer_uids = Vec::new();
        let mut seen_peer_uids = HashSet::new();
        for conv in &conversations {
            if !conv.participant_uid.is_empty()
                && seen_peer_uids.insert(conv.participant_uid.clone())
            {
                peer_uids.push(conv.participant_uid.clone());
            }
        }

        let resolver = RecipientResolver::new(self.transport);
        let mut profile_map = HashMap::new();
        for chunk in peer_uids.chunks(50) {
            match resolver.resolve_by_uids(chunk).await {
                Ok(profiles) => {
                    for p in profiles {
                        profile_map.insert(p.user_id.clone(), p);
                    }
                }
                Err(e) => {
                    warn!("Failed to resolve profile chunk: {e}");
                }
            }
        }

        let mut discovered = Vec::new();
        for conv in conversations {
            let uid = &conv.participant_uid;
            let (username, display_name, avatar_url, profile_resolved) =
                if let Some(prof) = profile_map.get(uid) {
                    let u = if prof.unique_id.is_empty() {
                        uid.clone()
                    } else {
                        prof.unique_id.clone()
                    };
                    let d = if prof.nick_name.trim().is_empty() {
                        u.clone()
                    } else {
                        prof.nick_name.clone()
                    };
                    (u, d, prof.avatar_url.clone(), true)
                } else {
                    (uid.clone(), uid.clone(), None, false)
                };

            discovered.push(DiscoveredRecipient {
                recipient_uid: uid.clone(),
                username,
                display_name,
                avatar_url,
                conversation_id: conv.conversation_id,
                last_message_timestamp: conv.last_message_timestamp,
                read_index: conv.read_index,
                max_index: conv.max_index,
                has_unread: conv.unread_count > 0,
                profile_resolved,
            });
        }

        Ok(discovered)
    }

    pub fn find_verified_message<'m>(
        messages: &'m [ImMessage],
        client_message_id: &str,
        expected_sender_uid: u64,
        min_create_time_ms: u64,
    ) -> Option<&'m ImMessage> {
        for msg in messages {
            // Check sender UID
            if expected_sender_uid != 0 && msg.sender_uid != expected_sender_uid {
                continue;
            }

            // Check timestamp
            if min_create_time_ms != 0 && msg.create_time_ms < min_create_time_ms {
                continue;
            }

            // Check client_message_id
            if let Some(ref cid) = msg.client_message_id {
                if cid.eq_ignore_ascii_case(client_message_id) {
                    return Some(msg);
                }
            }

            // If message content contains client_message_id
            if msg.content.contains(client_message_id) {
                return Some(msg);
            }
        }
        None
    }
}
