use crate::types::EngineError;

/// A generic key-value header entry in the protobuf wire format.
/// Wire format:
///   Field 1 (string): key
///   Field 2 (string): value
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HeaderEntry {
    pub key: String,
    pub value: String,
}

impl HeaderEntry {
    pub fn new(key: impl Into<String>, value: impl Into<String>) -> Self {
        Self {
            key: key.into(),
            value: value.into(),
        }
    }

    pub fn encode_with_tag(&self, tag: u32, buf: &mut Vec<u8>) {
        let mut entry_buf = Vec::new();
        if !self.key.is_empty() {
            crate::proto::encode_string_field(1, &self.key, &mut entry_buf);
        }
        if !self.value.is_empty() {
            crate::proto::encode_string_field(2, &self.value, &mut entry_buf);
        }
        crate::proto::encode_length_delimited_field(tag, &entry_buf, buf);
    }

    pub fn decode(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut key = String::new();
        let mut value = String::new();
        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    key = crate::proto::decode_string(buf, &mut offset)?;
                }
                (2, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    value = crate::proto::decode_string(buf, &mut offset)?;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }
        Ok(Self { key, value })
    }
}

/// TikTok Frontier Gateway WebSocket Frame (Top-Level Framing).
/// Used for both outgoing mutations (Frame 05) and incoming responses/ACKs (Frame 06).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FrontierFrame {
    /// Field 1: Command / Method ID (10004 for Send Message, or server log/method ID in ACK)
    pub method: u64,
    /// Field 2: Sequence / Correlation ID (e.g. timestamp or monotonic counter)
    pub seq_id: u64,
    /// Field 3: Service ID (5 = Frontier Transport Service)
    pub service_id: u32,
    /// Field 4: Payload Type (1 = Protobuf)
    pub payload_type: u32,
    /// Field 5: Repeated header parameters
    pub headers: Vec<HeaderEntry>,
    /// Field 7: Payload encoding ("pb")
    pub payload_encoding: String,
    /// Field 8: Nested payload (IM envelope or inner ACK bytes)
    pub payload: Vec<u8>,
}

impl FrontierFrame {
    pub const FRONTIER_SERVICE_ID: u32 = 5;
    pub const PROTOBUF_PAYLOAD_TYPE: u32 = 1;
    pub const SEND_MESSAGE_METHOD: u64 = 10004;
    pub const PAYLOAD_ENCODING_PB: &'static str = "pb";

    pub fn new_request(seq_id: u64, headers: Vec<HeaderEntry>, payload: Vec<u8>) -> Self {
        Self {
            method: Self::SEND_MESSAGE_METHOD,
            seq_id,
            service_id: Self::FRONTIER_SERVICE_ID,
            payload_type: Self::PROTOBUF_PAYLOAD_TYPE,
            headers,
            payload_encoding: Self::PAYLOAD_ENCODING_PB.to_string(),
            payload,
        }
    }

    pub fn encode(&self) -> Vec<u8> {
        let mut buf = Vec::new();
        crate::proto::encode_varint_field(1, self.method, &mut buf);
        crate::proto::encode_varint_field(2, self.seq_id, &mut buf);
        crate::proto::encode_varint_field(3, self.service_id as u64, &mut buf);
        crate::proto::encode_varint_field(4, self.payload_type as u64, &mut buf);
        for h in &self.headers {
            h.encode_with_tag(5, &mut buf);
        }
        if !self.payload_encoding.is_empty() {
            crate::proto::encode_string_field(7, &self.payload_encoding, &mut buf);
        }
        if !self.payload.is_empty() {
            crate::proto::encode_length_delimited_field(8, &self.payload, &mut buf);
        }
        buf
    }

    pub fn decode(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut method = 0;
        let mut seq_id = 0;
        let mut service_id = 0;
        let mut payload_type = 0;
        let mut headers = Vec::new();
        let mut payload_encoding = String::new();
        let mut payload = Vec::new();

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_VARINT) => {
                    method = crate::proto::decode_varint(buf, &mut offset)?;
                }
                (2, crate::proto::WIRE_VARINT) => {
                    seq_id = crate::proto::decode_varint(buf, &mut offset)?;
                }
                (3, crate::proto::WIRE_VARINT) => {
                    service_id = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (4, crate::proto::WIRE_VARINT) => {
                    payload_type = crate::proto::decode_varint(buf, &mut offset)? as u32;
                }
                (5, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let entry_bytes = crate::proto::decode_length_delimited(buf, &mut offset)?;
                    headers.push(HeaderEntry::decode(entry_bytes)?);
                }
                (7, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    payload_encoding = crate::proto::decode_string(buf, &mut offset)?;
                }
                (8, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    let p = crate::proto::decode_length_delimited(buf, &mut offset)?;
                    payload = p.to_vec();
                }
                (fn_num, wt) => {
                    // Unknown fields: safely skip to preserve protocol forward compatibility
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }

        Ok(Self {
            method,
            seq_id,
            service_id,
            payload_type,
            headers,
            payload_encoding,
            payload,
        })
    }

    pub fn get_header(&self, key: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|h| h.key == key)
            .map(|h| h.value.as_str())
    }

    pub fn is_ack(&self) -> bool {
        self.get_header("is_ack").map(|v| v == "1").unwrap_or(false)
    }

    pub fn ack_code(&self) -> Option<&str> {
        self.get_header("code")
    }
}
