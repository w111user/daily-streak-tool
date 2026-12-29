use crate::account::AccountClient;
use crate::delivery::DeliveryEngine;
use crate::recipient::RecipientResolver;
use crate::session::Session;
use crate::streak::StreakClient;
use crate::transport::Transport;
use crate::types::{ws_error_codes, EngineError};
use crate::websocket::WebSocketSender;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::io::{self, BufRead, Write};
use tracing::{error, info};

#[derive(Debug, Serialize, Deserialize, Default)]
pub struct IpcRequest {
    pub id: u64,
    pub cmd: String,
    pub cookies_path: Option<String>,
    pub cookies: Option<HashMap<String, String>>,
    pub target_username: Option<String>,
    pub candidate_uids: Option<Vec<String>>,
    pub message_type: Option<String>,
    pub video_item_id: Option<String>,
    pub text: Option<String>,
    pub author_name: Option<String>,
    pub author_uid: Option<String>,
    pub author_sec_uid: Option<String>,
    pub video_title: Option<String>,
    pub thumb_url: Option<String>,
    pub cover_url: Option<String>,
    pub cover_width: Option<u32>,
    pub cover_height: Option<u32>,
    pub conversation_short_id: Option<u64>,
    pub device_id: Option<String>,
    pub dry_run: Option<bool>,
    pub use_websocket: Option<bool>,
    pub conversation_id: Option<String>,
    pub participant_uid: Option<String>,
    pub cursor: Option<u64>,
    pub limit: Option<u32>,
}

#[derive(Debug, Serialize)]
pub struct IpcResponse {
    pub id: u64,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
}

impl IpcResponse {
    pub fn success(id: u64, result: serde_json::Value) -> Self {
        Self {
            id,
            ok: true,
            result: Some(result),
            error: None,
            error_code: None,
        }
    }

    pub fn err(id: u64, error: String) -> Self {
        Self {
            id,
            ok: false,
            result: None,
            error: Some(error),
            error_code: None,
        }
    }

    pub fn err_with_code(id: u64, error: String, error_code: String) -> Self {
        Self {
            id,
            ok: false,
            result: None,
            error: Some(error),
            error_code: Some(error_code),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ClassifiedMessage {
    VideoCard {
        video_item_id: String,
        author_name: String,
        author_uid: String,
        author_sec_uid: String,
        thumb_url: String,
        cover_url: String,
        cover_width: Option<u32>,
        cover_height: Option<u32>,
        conversation_short_id: Option<u64>,
    },
    PlainText(String),
    Unsupported(String),
    Ambiguous(String),
    Missing,
}

impl IpcRequest {
    #[allow(clippy::result_large_err)]
    fn validate_video_item_id(item_id: &str) -> Result<String, ClassifiedMessage> {
        let trimmed = item_id.trim();
        if trimmed.is_empty() {
            return Err(ClassifiedMessage::Ambiguous(
                "video_item_id is missing or empty".to_string(),
            ));
        }
        if trimmed.contains("/photo/") || trimmed.contains("photo") {
            return Err(ClassifiedMessage::Unsupported(format!(
                "PHOTO_UNSUPPORTED: Item ID '{trimmed}' is a photo carousel post, not a valid video"
            )));
        }
        if !trimmed.chars().all(|c| c.is_ascii_digit()) {
            return Err(ClassifiedMessage::Unsupported(format!(
                "UNKNOWN_CONTENT_TYPE: Invalid non-numeric item ID '{trimmed}'"
            )));
        }
        Ok(trimmed.to_string())
    }

    pub fn classify_message(&self) -> ClassifiedMessage {
        // 1. Explicit message_type field takes precedence if supplied
        if let Some(ref mtype) = self.message_type {
            let mt = mtype.trim().to_lowercase();
            match mt.as_str() {
                "photo" | "photo_carousel" | "photo_unsupported" => {
                    ClassifiedMessage::Unsupported(
                        "PHOTO_UNSUPPORTED: TikTok Photo Mode / carousel posts are not supported for Video Card delivery".to_string(),
                    )
                }
                "unknown_content_type" => {
                    ClassifiedMessage::Unsupported(
                        "UNKNOWN_CONTENT_TYPE: Content type is unknown or unsupported".to_string(),
                    )
                }
                "video_card" | "video" => {
                    if let Some(ref raw_id) = self.video_item_id {
                        match Self::validate_video_item_id(raw_id) {
                            Ok(item_id) => ClassifiedMessage::VideoCard {
                                video_item_id: item_id,
                                author_name: self.author_name.clone().unwrap_or_default(),
                                author_uid: self.author_uid.clone().unwrap_or_default(),
                                author_sec_uid: self.author_sec_uid.clone().unwrap_or_default(),
                                thumb_url: self.thumb_url.clone().unwrap_or_default(),
                                cover_url: self.cover_url.clone().unwrap_or_default(),
                                cover_width: self.cover_width,
                                cover_height: self.cover_height,
                                conversation_short_id: self.conversation_short_id,
                            },
                            Err(rejection) => rejection,
                        }
                    } else {
                        ClassifiedMessage::Ambiguous(
                            "Message type 'video_card' specified but 'video_item_id' is missing or empty"
                                .to_string(),
                        )
                    }
                }
                "text" | "plain_text" => {
                    let text = self.text.clone().unwrap_or_default();
                    ClassifiedMessage::PlainText(text)
                }
                other => ClassifiedMessage::Unsupported(other.to_string()),
            }
        } else if self.cmd == "send_video_card" {
            // Explicit command send_video_card
            if let Some(ref raw_id) = self.video_item_id {
                match Self::validate_video_item_id(raw_id) {
                    Ok(item_id) => ClassifiedMessage::VideoCard {
                        video_item_id: item_id,
                        author_name: self.author_name.clone().unwrap_or_default(),
                        author_uid: self.author_uid.clone().unwrap_or_default(),
                        author_sec_uid: self.author_sec_uid.clone().unwrap_or_default(),
                        thumb_url: self.thumb_url.clone().unwrap_or_default(),
                        cover_url: self.cover_url.clone().unwrap_or_default(),
                        cover_width: self.cover_width,
                        cover_height: self.cover_height,
                        conversation_short_id: self.conversation_short_id,
                    },
                    Err(rejection) => rejection,
                }
            } else {
                ClassifiedMessage::Ambiguous(
                    "Command 'send_video_card' invoked but 'video_item_id' is missing or empty"
                        .to_string(),
                )
            }
        } else {
            // cmd == "send_message" without explicit message_type
            let has_video = self
                .video_item_id
                .as_ref()
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false);
            let has_text = self
                .text
                .as_ref()
                .map(|s| !s.trim().is_empty())
                .unwrap_or(false);

            if has_video && has_text {
                ClassifiedMessage::Ambiguous(
                    "Both 'video_item_id' and 'text' fields are present without explicit message_type"
                        .to_string(),
                )
            } else if has_video {
                match Self::validate_video_item_id(self.video_item_id.as_ref().unwrap()) {
                    Ok(item_id) => ClassifiedMessage::VideoCard {
                        video_item_id: item_id,
                        author_name: self.author_name.clone().unwrap_or_default(),
                        author_uid: self.author_uid.clone().unwrap_or_default(),
                        author_sec_uid: self.author_sec_uid.clone().unwrap_or_default(),
                        thumb_url: self.thumb_url.clone().unwrap_or_default(),
                        cover_url: self.cover_url.clone().unwrap_or_default(),
                        cover_width: self.cover_width,
                        cover_height: self.cover_height,
                        conversation_short_id: self.conversation_short_id,
                    },
                    Err(rejection) => rejection,
                }
            } else if has_text {
                ClassifiedMessage::PlainText(self.text.as_ref().unwrap().clone())
            } else {
                ClassifiedMessage::Missing
            }
        }
    }
}

pub struct IpcServer;

impl IpcServer {
    pub async fn run() -> Result<(), EngineError> {
        info!("Rust HTTP Engine IPC Server started. Listening on stdin...");

        let stdin = io::stdin();
        let mut reader = io::BufReader::new(stdin);
        let mut line = String::new();

        loop {
            line.clear();
            let bytes_read = reader.read_line(&mut line)?;
            if bytes_read == 0 {
                // EOF reached
                info!("IPC stdin reached EOF. Exiting gracefully.");
                break;
            }

            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }

            let req: IpcRequest = match serde_json::from_str(trimmed) {
                Ok(r) => r,
                Err(e) => {
                    let err_resp =
                        IpcResponse::err(0, format!("Failed to parse JSON request: {e}"));
                    Self::write_response(&err_resp)?;
                    continue;
                }
            };

            if req.cmd == "shutdown" {
                info!("Shutdown command received. Exiting IPC server.");
                let resp = IpcResponse::success(req.id, serde_json::json!({ "shutdown": true }));
                Self::write_response(&resp)?;
                break;
            }

            let resp = Self::handle_request(req).await;
            Self::write_response(&resp)?;
        }

        Ok(())
    }

    fn write_response(resp: &IpcResponse) -> Result<(), EngineError> {
        let json_str = serde_json::to_string(resp)?;
        let mut stdout = io::stdout().lock();
        stdout.write_all(json_str.as_bytes())?;
        stdout.write_all(b"\n")?;
        stdout.flush()?;
        Ok(())
    }

    fn create_session(req: &IpcRequest) -> Result<Session, EngineError> {
        let mut session = if let Some(ref path) = req.cookies_path {
            Session::from_file(path)?
        } else if let Some(ref cookies_map) = req.cookies {
            Session::new(cookies_map.clone(), None)
        } else {
            return Err(EngineError::SessionExpired(
                "Neither cookies_path nor cookies dictionary was provided".to_string(),
            ));
        };

        if let Some(ref did) = req.device_id {
            if !did.trim().is_empty() {
                session.set_device_id(Some(did.trim().to_string()));
            }
        }

        Ok(session)
    }

    fn create_transport(req: &IpcRequest) -> Result<Transport, EngineError> {
        let session = Self::create_session(req)?;
        Transport::new(session)
    }

    pub async fn handle_request(req: IpcRequest) -> IpcResponse {
        let id = req.id;

        match req.cmd.as_str() {
            "ping" => IpcResponse::success(id, serde_json::json!({ "pong": true })),

            "check_ws" => {
                let session = match Self::create_session(&req) {
                    Ok(s) => s,
                    Err(e) => {
                        return IpcResponse::err_with_code(
                            id,
                            e.to_string(),
                            ws_error_codes::MISSING_SESSION_CONTEXT.to_string(),
                        );
                    }
                };

                let ws_sender = WebSocketSender::new(&session);
                let result = ws_sender.check_handshake().await;

                if result.success {
                    let val = match serde_json::to_value(result) {
                        Ok(v) => v,
                        Err(e) => return IpcResponse::err(id, e.to_string()),
                    };
                    IpcResponse::success(id, val)
                } else {
                    let err_msg = result.error_message.clone().unwrap_or_else(|| {
                        format!(
                            "WebSocket handshake validation failed (HTTP {})",
                            result.http_status
                        )
                    });
                    let err_code = result
                        .error_code
                        .clone()
                        .unwrap_or_else(|| ws_error_codes::CONNECTION_FAILURE.to_string());
                    IpcResponse::err_with_code(id, err_msg, err_code)
                }
            }

            "check_session" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let account_client = AccountClient::new(&transport);
                match account_client.get_account_info().await {
                    Ok(account) => {
                        let val = match serde_json::to_value(account) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "validate_context" | "check_context" => {
                let session = match Self::create_session(&req) {
                    Ok(s) => s,
                    Err(e) => {
                        return IpcResponse::err_with_code(
                            id,
                            e.to_string(),
                            ws_error_codes::MISSING_SESSION_CONTEXT.to_string(),
                        );
                    }
                };

                let explicit_device_id = req.device_id.as_deref();
                let resolved = session.resolve_device_id(explicit_device_id);
                match resolved {
                    Some(did) if !did.trim().is_empty() => {
                        let source = if explicit_device_id.is_some() {
                            "explicit_argument"
                        } else if session.device_id.is_some() {
                            "session_context"
                        } else {
                            "cookie"
                        };
                        IpcResponse::success(
                            id,
                            serde_json::json!({
                                "valid": true,
                                "device_id": did.trim(),
                                "source": source,
                            }),
                        )
                    }
                    _ => IpcResponse::err_with_code(
                        id,
                        "Missing required 'device_id' in session context or arguments".to_string(),
                        ws_error_codes::MISSING_SESSION_CONTEXT.to_string(),
                    ),
                }
            }

            "resolve_recipients" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let uids = req.candidate_uids.unwrap_or_default();
                let resolver = RecipientResolver::new(&transport);
                match resolver.resolve_by_uids(&uids).await {
                    Ok(profiles) => {
                        let val = match serde_json::to_value(profiles) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "read_streaks" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let streak_client = StreakClient::new(&transport);
                match streak_client.get_streaks().await {
                    Ok(streaks) => {
                        let val = match serde_json::to_value(streaks) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "get_messages" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let client = crate::conversation::ConversationClient::new(&transport);
                let cursor = req.cursor.unwrap_or(0);
                let limit = req.limit.unwrap_or(50);
                let target_cid = if let Some(ref cid) = req.conversation_id {
                    Some(cid.clone())
                } else if let Some(ref p_uid) = req.participant_uid {
                    let my_uid = transport
                        .session()
                        .get_cookie("uid_tt")
                        .or_else(|| transport.session().get_cookie("user_id"))
                        .unwrap_or("0");
                    Some(
                        crate::conversation::ConversationClient::build_conversation_id(
                            my_uid, p_uid,
                        ),
                    )
                } else {
                    None
                };

                match client
                    .get_messages(target_cid.as_deref(), cursor, limit)
                    .await
                {
                    Ok(msgs) => {
                        let val = match serde_json::to_value(msgs) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "scan_conversations" | "discover_recipients" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let client = crate::conversation::ConversationClient::new(&transport);
                let cursor = req.cursor.unwrap_or(0);
                let limit = req.limit.unwrap_or(50);
                match client.discover_recipients(cursor, limit).await {
                    Ok(recipients) => {
                        let val = match serde_json::to_value(recipients) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "get_conversations_page" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let client = crate::conversation::ConversationClient::new(&transport);
                let cursor = req.cursor.unwrap_or(0);
                let limit = req.limit.unwrap_or(50);
                match client.get_conversations_page(cursor, limit).await {
                    Ok(page) => {
                        let val = match serde_json::to_value(page) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }
                    Err(e) => IpcResponse::err(id, e.to_string()),
                }
            }

            "send_message" | "send_video_card" => {
                let transport = match Self::create_transport(&req) {
                    Ok(t) => t,
                    Err(e) => return IpcResponse::err(id, e.to_string()),
                };

                let target_username = match req.target_username {
                    Some(ref u) => u.as_str(),
                    None => return IpcResponse::err(id, "Missing 'target_username'".to_string()),
                };

                let candidate_uids = req.candidate_uids.clone().unwrap_or_default();
                let dry_run = req.dry_run.unwrap_or(false);
                let explicit_device_id = req.device_id.as_deref();

                match req.classify_message() {
                    ClassifiedMessage::VideoCard {
                        video_item_id,
                        author_name,
                        author_uid,
                        author_sec_uid,
                        thumb_url,
                        cover_url,
                        cover_width,
                        cover_height,
                        conversation_short_id,
                    } => {
                        let engine = DeliveryEngine::new(&transport);
                        let result = engine
                            .execute_send_ws(
                                target_username,
                                &candidate_uids,
                                &video_item_id,
                                &author_uid,
                                &author_sec_uid,
                                &author_name,
                                &thumb_url,
                                &cover_url,
                                cover_width,
                                cover_height,
                                conversation_short_id,
                                explicit_device_id,
                                dry_run,
                            )
                            .await;

                        let val = match serde_json::to_value(result) {
                            Ok(v) => v,
                            Err(e) => return IpcResponse::err(id, e.to_string()),
                        };
                        IpcResponse::success(id, val)
                    }

                    ClassifiedMessage::PlainText(_) => {
                        IpcResponse::err_with_code(
                            id,
                            "UNSUPPORTED_MESSAGE_TYPE: Plain text message format is not supported by native WebSocket transport".to_string(),
                            "UNSUPPORTED_MESSAGE_TYPE".to_string(),
                        )
                    }

                    ClassifiedMessage::Unsupported(typ) => {
                        IpcResponse::err_with_code(
                            id,
                            format!("UNSUPPORTED_MESSAGE_TYPE: Message format '{typ}' is not supported"),
                            "UNSUPPORTED_MESSAGE_TYPE".to_string(),
                        )
                    }

                    ClassifiedMessage::Ambiguous(reason) => {
                        IpcResponse::err_with_code(
                            id,
                            format!("AMBIGUOUS_MESSAGE_TYPE: {reason}"),
                            "AMBIGUOUS_MESSAGE_TYPE".to_string(),
                        )
                    }

                    ClassifiedMessage::Missing => {
                        IpcResponse::err_with_code(
                            id,
                            "MISSING_MESSAGE_TYPE: No supported message content provided (missing video_item_id or text)".to_string(),
                            "MISSING_MESSAGE_TYPE".to_string(),
                        )
                    }
                }
            }

            unknown => {
                error!("Unknown command: {unknown}");
                IpcResponse::err(id, format!("Unknown command: '{unknown}'"))
            }
        }
    }
}
