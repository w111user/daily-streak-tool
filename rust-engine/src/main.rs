use daily_streak_engine::account::AccountClient;
use daily_streak_engine::conversation::ConversationClient;
use daily_streak_engine::ipc::IpcServer;
use daily_streak_engine::recipient::RecipientResolver;
use daily_streak_engine::session::Session;
use daily_streak_engine::streak::StreakClient;
use daily_streak_engine::transport::Transport;
use daily_streak_engine::types::{ws_error_codes, HandshakeValidationResult};
use daily_streak_engine::version;
use daily_streak_engine::websocket::WebSocketSender;
use std::env;
use std::process::ExitCode;
use tracing_subscriber::{layer::SubscriberExt, util::SubscriberInitExt, EnvFilter};

#[tokio::main]
async fn main() -> ExitCode {
    // Direct all tracing logs to STDERR so STDOUT remains 100% clean for JSON IPC
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::registry()
        .with(filter)
        .with(tracing_subscriber::fmt::layer().with_writer(std::io::stderr))
        .init();

    let args: Vec<String> = env::args().collect();

    // Default to IPC server if no arguments or `--ipc` provided
    if args.len() <= 1 || args.contains(&"--ipc".to_string()) {
        if let Err(e) = IpcServer::run().await {
            eprintln!("IPC Server error: {e}");
            return ExitCode::FAILURE;
        }
        return ExitCode::SUCCESS;
    }

    match args[1].as_str() {
        "version" | "--version" | "-v" => {
            println!("daily-streak-engine v{}", version());
            ExitCode::SUCCESS
        }

        "check-session" => {
            if args.len() < 3 {
                eprintln!("Usage: daily-streak-engine check-session <cookies.json>");
                return ExitCode::FAILURE;
            }
            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let transport = match Transport::new(session) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("Transport error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let client = AccountClient::new(&transport);
            match client.get_account_info().await {
                Ok(info) => {
                    println!("{}", serde_json::to_string_pretty(&info).unwrap());
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("Check session failed: {e}");
                    ExitCode::FAILURE
                }
            }
        }

        "read-streaks" => {
            if args.len() < 3 {
                eprintln!("Usage: daily-streak-engine read-streaks <cookies.json>");
                return ExitCode::FAILURE;
            }
            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let transport = match Transport::new(session) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("Transport error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let client = StreakClient::new(&transport);
            match client.get_streaks().await {
                Ok(streaks) => {
                    println!("{}", serde_json::to_string_pretty(&streaks).unwrap());
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("Read streaks failed: {e}");
                    ExitCode::FAILURE
                }
            }
        }

        "resolve-recipients" => {
            if args.len() < 4 {
                eprintln!(
                    "Usage: daily-streak-engine resolve-recipients <cookies.json> <uid1> [uid2...]"
                );
                return ExitCode::FAILURE;
            }
            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let transport = match Transport::new(session) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("Transport error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let uids = args[3..].to_vec();
            let resolver = RecipientResolver::new(&transport);
            match resolver.resolve_by_uids(&uids).await {
                Ok(profiles) => {
                    println!("{}", serde_json::to_string_pretty(&profiles).unwrap());
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("Resolve recipients failed: {e}");
                    ExitCode::FAILURE
                }
            }
        }

        "check-ws" => {
            if args.len() < 3 {
                eprintln!("Usage: daily-streak-engine check-ws <cookies.json> [device_id]");
                let fail_result = HandshakeValidationResult::failure(
                    ws_error_codes::MISSING_SESSION_CONTEXT,
                    "Usage: daily-streak-engine check-ws <cookies.json> [device_id]".to_string(),
                    String::new(),
                    0,
                    0,
                );
                println!("{}", serde_json::to_string_pretty(&fail_result).unwrap());
                return ExitCode::FAILURE;
            }

            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    let fail_result = HandshakeValidationResult::failure(
                        ws_error_codes::MISSING_SESSION_CONTEXT,
                        format!("Session error: {e}"),
                        String::new(),
                        0,
                        0,
                    );
                    println!("{}", serde_json::to_string_pretty(&fail_result).unwrap());
                    return ExitCode::FAILURE;
                }
            };

            let ws_sender = WebSocketSender::new(&session);
            let result = ws_sender.check_handshake().await;
            println!("{}", serde_json::to_string_pretty(&result).unwrap());

            if result.success {
                ExitCode::SUCCESS
            } else {
                ExitCode::FAILURE
            }
        }

        "get-messages" => {
            if args.len() < 3 {
                eprintln!("Usage: daily-streak-engine get-messages <cookies.json> [conversation_id] [cursor] [limit]");
                return ExitCode::FAILURE;
            }
            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let transport = match Transport::new(session) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("Transport error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let conv_id = args
                .get(3)
                .map(|s| s.as_str())
                .filter(|s| !s.is_empty() && *s != "--all");
            let cursor = args.get(4).and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
            let limit = args
                .get(5)
                .and_then(|s| s.parse::<u32>().ok())
                .unwrap_or(50);
            let client = ConversationClient::new(&transport);
            match client.get_messages(conv_id, cursor, limit).await {
                Ok(messages) => {
                    println!("{}", serde_json::to_string_pretty(&messages).unwrap());
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("Get messages failed: {e}");
                    ExitCode::FAILURE
                }
            }
        }

        "scan-conversations" => {
            if args.len() < 3 {
                eprintln!(
                    "Usage: daily-streak-engine scan-conversations <cookies.json> [cursor] [limit]"
                );
                return ExitCode::FAILURE;
            }
            let session = match Session::from_file(&args[2]) {
                Ok(s) => s,
                Err(e) => {
                    eprintln!("Session error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let transport = match Transport::new(session) {
                Ok(t) => t,
                Err(e) => {
                    eprintln!("Transport error: {e}");
                    return ExitCode::FAILURE;
                }
            };
            let cursor = args.get(3).and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
            let limit = args
                .get(4)
                .and_then(|s| s.parse::<u32>().ok())
                .unwrap_or(50);
            let client = ConversationClient::new(&transport);
            match client.discover_recipients(cursor, limit).await {
                Ok(recipients) => {
                    println!("{}", serde_json::to_string_pretty(&recipients).unwrap());
                    ExitCode::SUCCESS
                }
                Err(e) => {
                    eprintln!("Scan conversations failed: {e}");
                    ExitCode::FAILURE
                }
            }
        }

        cmd => {
            eprintln!("Unknown command: '{cmd}'");
            eprintln!("Commands:");
            eprintln!("  --ipc                                Run JSON-Lines IPC daemon");
            eprintln!("  check-session <cookies.json>         Validate session cookies");
            eprintln!("  check-ws <cookies.json> [device_id]  Validate WebSocket handshake");
            eprintln!("  read-streaks <cookies.json>          Read streak status");
            eprintln!("  resolve-recipients <cookies> <uids>  Resolve recipient UIDs");
            eprintln!("  version                              Show version");
            ExitCode::FAILURE
        }
    }
}
