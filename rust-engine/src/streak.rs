use crate::proto::decode_streaks_response;
use crate::transport::Transport;
use crate::types::{EngineError, StreakInfo};

pub struct StreakClient<'a> {
    transport: &'a Transport,
}

impl<'a> StreakClient<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }

    pub async fn get_streaks(&self) -> Result<Vec<StreakInfo>, EngineError> {
        let url = "https://api16-normal-c-alisg.tiktokv.com/tiktok/v1/im/streaks/get?aid=1233";
        let bytes = self.transport.get_bytes(url, None).await?;
        let streaks = decode_streaks_response(&bytes)?;
        Ok(streaks)
    }

    pub async fn get_streak_for_conversation(
        &self,
        conversation_id: &str,
    ) -> Result<Option<StreakInfo>, EngineError> {
        let streaks = self.get_streaks().await?;
        Ok(streaks
            .into_iter()
            .find(|s| s.conversation_id == conversation_id))
    }
}
