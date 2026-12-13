use crate::frontier::HeaderEntry;
use crate::types::EngineError;
use serde::{Deserialize, Serialize};

/// Media thumbnail payload structure used inside TikTok video cards.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct MediaThumbnail {
    pub url_list: Vec<String>,
    pub uri: String,
}

impl MediaThumbnail {
    pub fn new(url: impl Into<String>) -> Self {
        let u = url.into();
        Self {
            url_list: vec![u.clone()],
            uri: u,
        }
    }
}

/// Native TikTok Video Card content payload (JSON-serialized inside Protobuf Field 4).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct VideoCardPayload {
    #[serde(rename = "aweType")]
    pub awe_type: u32,
    #[serde(rename = "itemId")]
    pub item_id: String,
    pub uid: String,
    #[serde(rename = "secUID")]
    pub sec_uid: String,
    pub content_name: String,
    pub content_thumb: MediaThumbnail,
    pub cover_url: MediaThumbnail,
    pub cover_width: u32,
    pub cover_height: u32,
}

impl VideoCardPayload {
    pub const VIDEO_CARD_AWE_TYPE: u32 = 800;
    pub const DEFAULT_COVER_WIDTH: u32 = 576;
    pub const DEFAULT_COVER_HEIGHT: u32 = 1024;

    #[allow(clippy::too_many_arguments)]
    pub fn new(
        item_id: impl Into<String>,
        author_uid: impl Into<String>,
        author_sec_uid: impl Into<String>,
        author_name: impl Into<String>,
        thumb_url: impl Into<String>,
        cover_url: impl Into<String>,
        cover_width: Option<u32>,
        cover_height: Option<u32>,
    ) -> Self {
        Self {
            awe_type: Self::VIDEO_CARD_AWE_TYPE,
            item_id: item_id.into(),
            uid: author_uid.into(),
            sec_uid: author_sec_uid.into(),
            content_name: author_name.into(),
            content_thumb: MediaThumbnail::new(thumb_url),
            cover_url: MediaThumbnail::new(cover_url),
            cover_width: cover_width.unwrap_or(Self::DEFAULT_COVER_WIDTH),
            cover_height: cover_height.unwrap_or(Self::DEFAULT_COVER_HEIGHT),
        }
    }

    pub fn to_json(&self) -> Result<String, EngineError> {
        serde_json::to_string(self).map_err(|e| {
            EngineError::ProtobufError(format!("Video card JSON serialization failed: {e}"))
        })
    }

    pub fn from_json(json_str: &str) -> Result<Self, EngineError> {
        serde_json::from_str(json_str).map_err(|e| {
            EngineError::ProtobufError(format!("Video card JSON deserialization failed: {e}"))
        })
    }
}

/// Service 609 Send Message Request (Field 100 inside IM Envelope Field 8).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SendMessageRequest {
    /// Field 1: Canonical Conversation ID ("0:1:<min_uid>:<max_uid>")
    pub conversation_id: String,
    /// Field 2: Conversation Type (1 = One-on-one Peer DM)
    pub conversation_type: u32,
    /// Field 3: Conversation Short ID / Index
    pub conversation_short_id: u64,
    /// Field 4: Content string (JSON payload for Video Card)
    pub content: String,
    /// Field 5: Extension key-value attributes ("s:client_message_id", "s:mentioned_users")
    pub ext: Vec<HeaderEntry>,
    /// Field 6: Message Type (8 = Video Card)
    pub message_type: u32,
    /// Field 7: Ticket field ("deprecated")
    pub ticket: String,
    /// Field 8: Client message UUIDv4
    pub client_message_id: String,
}

impl SendMessageRequest {
    pub const CONVERSATION_TYPE_PEER: u32 = 1;
    pub const MESSAGE_TYPE_VIDEO_CARD: u32 = 8;
    pub const TICKET_DEPRECATED: &'static str = "deprecated";

    pub fn new_video_card(
        conversation_id: impl Into<String>,
        conversation_short_id: u64,
        client_message_id: impl Into<String>,
        video_card_json: impl Into<String>,
    ) -> Self {
        let cid = client_message_id.into();
        let ext = vec![
            HeaderEntry::new("s:mentioned_users", ""),
            HeaderEntry::new("s:client_message_id", cid.clone()),
        ];

        Self {
            conversation_id: conversation_id.into(),
            conversation_type: Self::CONVERSATION_TYPE_PEER,
            conversation_short_id,
            content: video_card_json.into(),
            ext,
            message_type: Self::MESSAGE_TYPE_VIDEO_CARD,
            ticket: Self::TICKET_DEPRECATED.to_string(),
            client_message_id: cid,
        }
    }

    /// Encodes the inner request into Field 100 of the Service 609 payload.
    pub fn encode_to_envelope_payload(&self) -> Vec<u8> {
        let mut inner_buf = Vec::new();
        if !self.conversation_id.is_empty() {
            crate::proto::encode_string_field(1, &self.conversation_id, &mut inner_buf);
        }
        crate::proto::encode_varint_field(2, self.conversation_type as u64, &mut inner_buf);
        crate::proto::encode_varint_field(3, self.conversation_short_id, &mut inner_buf);
        if !self.content.is_empty() {
            crate::proto::encode_string_field(4, &self.content, &mut inner_buf);
        }
        for e in &self.ext {
            e.encode_with_tag(5, &mut inner_buf);
        }
        crate::proto::encode_varint_field(6, self.message_type as u64, &mut inner_buf);
        if !self.ticket.is_empty() {
            crate::proto::encode_string_field(7, &self.ticket, &mut inner_buf);
        }
        if !self.client_message_id.is_empty() {
            crate::proto::encode_string_field(8, &self.client_message_id, &mut inner_buf);
        }

        // Wrap inside Field 100
        let mut payload_buf = Vec::new();
        crate::proto::encode_length_delimited_field(100, &inner_buf, &mut payload_buf);
        payload_buf
    }

    /// Decodes from the Service 609 envelope payload (containing Field 100).
    pub fn decode_from_envelope_payload(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut body_bytes: Option<&[u8]> = None;

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (100, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    body_bytes = Some(crate::proto::decode_length_delimited(buf, &mut offset)?);
                    break;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }

        let body = body_bytes.ok_or_else(|| {
            EngineError::ProtobufError("Missing Field 100 in Service 609 message body".to_string())
        })?;

        let mut b_offset = 0;
        let mut conversation_id = String::new();
        let mut conversation_type = 0;
        let mut conversation_short_id = 0;
        let mut content = String::new();
        let mut ext = Vec::new();
        let mut message_type = 0;
        let mut ticket = String::new();
        let mut client_message_id = String::new();

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(body, &mut b_offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    conversation_id = crate::proto::decode_string(body, &mut b_offset)?;
                }
                (2, crate::proto::WIRE_VARINT) => {
                    conversation_type = crate::proto::decode_varint(body, &mut b_offset)? as u32;
                }
                (3, crate::proto::WIRE_VARINT) => {
                    conversation_short_id = crate::proto::decode_varint(body, &mut b_offset)?;
                }
                (4, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    content = crate::proto::decode_string(body, &mut b_offset)?;
                }
                (5, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let e_bytes = crate::proto::decode_length_delimited(body, &mut b_offset)?;
                    ext.push(HeaderEntry::decode(e_bytes)?);
                }
                (6, crate::proto::WIRE_VARINT) => {
                    message_type = crate::proto::decode_varint(body, &mut b_offset)? as u32;
                }
                (7, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    ticket = crate::proto::decode_string(body, &mut b_offset)?;
                }
                (8, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    client_message_id = crate::proto::decode_string(body, &mut b_offset)?;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, body, &mut b_offset)?;
                }
            }
        }

        Ok(Self {
            conversation_id,
            conversation_type,
            conversation_short_id,
            content,
            ext,
            message_type,
            ticket,
            client_message_id,
        })
    }
}
