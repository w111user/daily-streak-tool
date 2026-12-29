use crate::session::Session;
use crate::types::{EngineError, TransportFailureCategory};
use reqwest::header::HeaderMap;
use reqwest::Client;
use std::time::Duration;

#[derive(Clone)]
pub struct Transport {
    client: Client,
    pub session: Session,
}

impl Transport {
    pub fn new(session: Session) -> Result<Self, EngineError> {
        let client = Client::builder()
            .timeout(Duration::from_secs(25))
            .connect_timeout(Duration::from_secs(10))
            .pool_idle_timeout(Duration::from_secs(90))
            .pool_max_idle_per_host(5)
            .tcp_nodelay(true)
            .gzip(true)
            .build()?;

        Ok(Self { client, session })
    }

    pub fn client(&self) -> &Client {
        &self.client
    }

    pub fn session(&self) -> &Session {
        &self.session
    }

    pub async fn get_json<T: serde::de::DeserializeOwned>(
        &self,
        url: &str,
        extra_headers: Option<HeaderMap>,
    ) -> Result<T, EngineError> {
        let mut headers = self.session.default_headers()?;
        if let Some(extra) = extra_headers {
            headers.extend(extra);
        }

        let resp = self.client.get(url).headers(headers).send().await?;

        let status = resp.status();
        if !status.is_success() {
            let body_snippet = resp.text().await.unwrap_or_default();
            let snippet = if body_snippet.len() > 200 {
                &body_snippet[..200]
            } else {
                &body_snippet
            };
            return Err(EngineError::Internal(format!(
                "HTTP request to {url} failed with status {status}: {snippet}"
            )));
        }

        let parsed = resp.json::<T>().await?;
        Ok(parsed)
    }

    pub async fn get_bytes(
        &self,
        url: &str,
        extra_headers: Option<HeaderMap>,
    ) -> Result<Vec<u8>, EngineError> {
        let mut headers = self.session.default_headers()?;
        if let Some(extra) = extra_headers {
            headers.extend(extra);
        }

        let resp = self.client.get(url).headers(headers).send().await?;
        let status = resp.status();
        if !status.is_success() {
            return Err(EngineError::Internal(format!(
                "HTTP GET to {url} failed with status {status}"
            )));
        }

        let bytes = resp.bytes().await?;
        Ok(bytes.to_vec())
    }

    pub async fn post_proto(
        &self,
        url: &str,
        body: Vec<u8>,
        extra_headers: Option<HeaderMap>,
    ) -> Result<(reqwest::StatusCode, Vec<u8>), EngineError> {
        let mut headers = self.session.default_headers()?;
        headers.insert(
            reqwest::header::CONTENT_TYPE,
            reqwest::header::HeaderValue::from_static("application/x-protobuf"),
        );
        headers.insert(
            reqwest::header::ACCEPT,
            reqwest::header::HeaderValue::from_static("application/x-protobuf"),
        );
        if let Some(extra) = extra_headers {
            headers.extend(extra);
        }

        let resp = match self
            .client
            .post(url)
            .headers(headers)
            .body(body)
            .send()
            .await
        {
            Ok(r) => r,
            Err(e) => {
                let category = TransportFailureCategory::from_reqwest_error(&e);
                return Err(EngineError::TransportFailure {
                    category,
                    error: e.to_string(),
                });
            }
        };

        let status = resp.status();
        let bytes = match resp.bytes().await {
            Ok(b) => b,
            Err(e) => {
                // Server ALREADY received the request and sent HTTP status code!
                // Any subsequent read failure is post-submission (Category 7).
                return Err(EngineError::TransportFailure {
                    category: TransportFailureCategory::ResponseBodyReadFailure,
                    error: format!(
                        "Failed to read response body after receiving HTTP {status}: {e}"
                    ),
                });
            }
        };

        Ok((status, bytes.to_vec()))
    }
}
