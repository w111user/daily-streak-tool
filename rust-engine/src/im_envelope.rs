use crate::frontier::HeaderEntry;
use crate::types::EngineError;

/// TikTok IM Inner Envelope for outgoing mutations (Service 100 / Method 10004).
/// Corresponds to Field 8 of the Frontier request frame.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ImEnvelope {
    /// Field 1: Service ID (100 = IM Service)
    pub service_id: u32,
    /// Field 2: Method (10004 = Send Message)
    pub method: u64,
    /// Field 3: SDK Version (e.g. "1.8.5")
    pub sdk_version: String,
    /// Field 5: Inbox Type (e.g. 3)
    pub inbox_type: u32,
    /// Field 7: Build Revision (e.g. "feffaa1:master")
    pub build_revision: String,
    /// Field 8: Nested Send Message Body (Service 609 message body bytes)
    pub payload: Vec<u8>,
    /// Field 9: Device ID (e.g. "7656371827538658836")
    pub device_id: String,
    /// Field 11: Channel / Platform ("web")
    pub channel: String,
    /// Field 15: Context metadata headers
    pub headers: Vec<HeaderEntry>,
    /// Field 18: Flag (1)
    pub flag: u32,
}

impl ImEnvelope {
    pub const DEFAULT_SERVICE_ID: u32 = 100;
    pub const DEFAULT_METHOD: u64 = 10004;
    pub const DEFAULT_SDK_VERSION: &'static str = "1.8.5";
    pub const DEFAULT_INBOX_TYPE: u32 = 3;
    pub const DEFAULT_BUILD_REVISION: &'static str = "feffaa1:master";
    pub const DEFAULT_CHANNEL: &'static str = "web";
    pub const DEFAULT_FLAG: u32 = 1;

    pub fn new_request(
        device_id: impl Into<String>,
        payload: Vec<u8>,
        headers: Vec<HeaderEntry>,
    ) -> Self {
        Self {
            service_id: Self::DEFAULT_SERVICE_ID,
            method: Self::DEFAULT_METHOD,
            sdk_version: Self::DEFAULT_SDK_VERSION.to_string(),
            inbox_type: Self::DEFAULT_INBOX_TYPE,
            build_revision: Self::DEFAULT_BUILD_REVISION.to_string(),
            payload,
            device_id: device_id.into(),
            channel: Self::DEFAULT_CHANNEL.to_string(),
            headers,
            flag: Self::DEFAULT_FLAG,
        }
    }

    pub fn encode(&self) -> Vec<u8> {
        let mut buf = Vec::new();
        crate::proto::encode_varint_field(1, self.service_id as u64, &mut buf);
        crate::proto::encode_varint_field(2, self.method, &mut buf);
        if !self.sdk_version.is_empty() {
            crate::proto::encode_string_field(3, &self.sdk_version, &mut buf);
        }
        crate::proto::encode_varint_field(5, self.inbox_type as u64, &mut buf);
        if !self.build_revision.is_empty() {
            crate::proto::encode_string_field(7, &self.build_revision, &mut buf);
        }
        if !self.payload.is_empty() {
            crate::proto::encode_length_delimited_field(8, &self.payload, &mut buf);
        }
        if !self.device_id.is_empty() {
            crate::proto::encode_string_field(9, &self.device_id, &mut buf);
        }
        if !self.channel.is_empty() {
            crate::proto::encode_string_field(11, &self.channel, &mut buf);
        }
        for h in &self.headers {
            h.encode_with_tag(15, &mut buf);
        }
        crate::proto::encode_varint_field(18, self.flag as u64, &mut buf);
        buf
    }

    pub fn decode(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut service_id = 0;
        let mut method = 0;
        let mut sdk_version = String::new();
        let mut inbox_type = 0;
        let mut build_revision = String::new();
        let mut payload = Vec::new();
        let mut device_id = String::new();
        let mut channel = String::new();
        let mut headers = Vec::new();
        let mut flag = 0;

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_VARINT) => {
                    service_id = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (2, crate::proto::WIRE_VARINT) => {
                    method = crate::proto::decode_varint(buf, &mut offset)?;
                }
                (3, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    sdk_version = crate::proto::decode_string(buf, &mut offset)?;
                }
                (5, crate::proto::WIRE_VARINT) => {
                    inbox_type = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (7, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    build_revision = crate::proto::decode_string(buf, &mut offset)?;
                }
                (8, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let p = crate::proto::decode_length_delimited(buf, &mut offset)?;
                    payload = p.to_vec();
                }
                (9, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    device_id = crate::proto::decode_string(buf, &mut offset)?;
                }
                (11, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    channel = crate::proto::decode_string(buf, &mut offset)?;
                }
                (15, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let entry_bytes = crate::proto::decode_length_delimited(buf, &mut offset)?;
                    headers.push(HeaderEntry::decode(entry_bytes)?);
                }
                (18, crate::proto::WIRE_VARINT) => {
                    flag = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }

        Ok(Self {
            service_id,
            method,
            sdk_version,
            inbox_type,
            build_revision,
            payload,
            device_id,
            channel,
            headers,
            flag,
        })
    }
}

/// TikTok IM Inner Envelope for incoming ACK responses.
/// Corresponds to Field 8 of the Frontier ACK frame (Frame 06).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ImAckEnvelope {
    /// Field 1: Service ID (100)
    pub service_id: u32,
    /// Field 2: Method (10004)
    pub method: u64,
    /// Field 3: Status code (0 = Success)
    pub status_code: u32,
    /// Field 4: Status message (e.g. "OK")
    pub status_message: String,
    /// Field 6: Service 609 ACK body bytes
    pub payload: Vec<u8>,
    /// Field 7: Server Log ID string
    pub log_id: Option<String>,
    /// Field 10: Server timestamp ms
    pub timestamp_ms: Option<u64>,
    /// Field 14: Data center region (e.g. "Singapore-Central")
    pub dc_region: Option<String>,
    /// Field 15: Authoritative sender user ID (e.g. 7560756121511429140)
    pub sender_uid: Option<u64>,
}

impl ImAckEnvelope {
    pub fn decode(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut service_id = 0;
        let mut method = 0;
        let mut status_code = 0;
        let mut status_message = String::new();
        let mut payload = Vec::new();
        let mut log_id = None;
        let mut timestamp_ms = None;
        let mut dc_region = None;
        let mut sender_uid = None;

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_VARINT) => {
                    service_id = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (2, crate::proto::WIRE_VARINT) => {
                    method = crate::proto::decode_varint(buf, &mut offset)?;
                }
                (3, crate::proto::WIRE_VARINT) => {
                    status_code = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (4, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    status_message = crate::proto::decode_string(buf, &mut offset)?;
                }
                (6, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let p = crate::proto::decode_length_delimited(buf, &mut offset)?;
                    payload = p.to_vec();
                }
                (7, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    log_id = Some(crate::proto::decode_string(buf, &mut offset)?);
                }
                (10, crate::proto::WIRE_VARINT) => {
                    timestamp_ms = Some(crate::proto::decode_varint(buf, &mut offset)?);
                }
                (14, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    dc_region = Some(crate::proto::decode_string(buf, &mut offset)?);
                }
                (15, crate::proto::WIRE_VARINT) => {
                    sender_uid = Some(crate::proto::decode_varint(buf, &mut offset)?);
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }

        Ok(Self {
            service_id,
            method,
            status_code,
            status_message,
            payload,
            log_id,
            timestamp_ms,
            dc_region,
            sender_uid,
        })
    }
}
