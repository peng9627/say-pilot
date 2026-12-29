#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde_json::{Map, Value};
use std::env;
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command as ProcessCommand, Stdio};
use std::sync::Mutex;
use std::thread;
use tauri::{AppHandle, Emitter, Manager, State};

struct BridgeProcess {
    child: Child,
    stdin: ChildStdin,
}

#[derive(Default)]
struct BridgeState {
    process: Mutex<Option<BridgeProcess>>,
}

fn python_executable() -> String {
    if let Ok(value) = env::var("SAY_PILOT_PYTHON") {
        if !value.trim().is_empty() {
            return value;
        }
    }
    if cfg!(windows) {
        "python".to_string()
    } else {
        "python3".to_string()
    }
}

fn configure_python_path(command: &mut ProcessCommand, root: &PathBuf) {
    let src = root.join("src");
    let separator = if cfg!(windows) { ";" } else { ":" };
    let current = env::var("PYTHONPATH").unwrap_or_default();
    let mut entries = Vec::new();
    if src.exists() {
        entries.push(src.to_string_lossy().to_string());
    }
    if !current.is_empty() {
        entries.push(current);
    }
    if !entries.is_empty() {
        command.env("PYTHONPATH", entries.join(separator));
    }
}

fn spawn_bridge(app: &AppHandle) -> Result<BridgeProcess, String> {
    let mut command = ProcessCommand::new(python_executable());
    command
        .args(["-m", "say_pilot.voice.ui_bridge"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());

    if let Ok(root) = env::var("SAY_PILOT_PROJECT_ROOT") {
        if !root.trim().is_empty() {
            let root_path = PathBuf::from(root);
            command.current_dir(&root_path);
            configure_python_path(&mut command, &root_path);
        }
    }

    let mut child = command
        .spawn()
        .map_err(|error| format!("无法启动语音后台：{error}"))?;
    let stdout = child
        .stdout
        .take()
        .ok_or_else(|| "语音后台没有可读输出".to_string())?;
    let app_handle = app.clone();
    thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else { break };
            let Ok(payload) = serde_json::from_str::<Value>(&line) else {
                continue;
            };
            if app_handle.emit("bridge-event", payload).is_err() {
                break;
            }
        }
    });
    let stdin = child
        .stdin
        .take()
        .ok_or_else(|| "语音后台没有可写输入".to_string())?;
    Ok(BridgeProcess { child, stdin })
}

fn merge_command(action: String, payload: Option<Value>) -> Value {
    let mut command = Map::new();
    command.insert("action".to_string(), Value::String(action));
    if let Some(Value::Object(fields)) = payload {
        command.extend(fields);
    }
    Value::Object(command)
}

#[tauri::command]
fn send_bridge_command(
    state: State<'_, BridgeState>,
    action: String,
    payload: Option<Value>,
) -> Result<(), String> {
    let command = merge_command(action, payload);
    let line = serde_json::to_string(&command).map_err(|error| error.to_string())?;
    let mut guard = state
        .process
        .lock()
        .map_err(|_| "语音后台状态锁已损坏".to_string())?;
    let process = guard
        .as_mut()
        .ok_or_else(|| "语音后台没有启动".to_string())?;
    process
        .stdin
        .write_all(format!("{line}\n").as_bytes())
        .map_err(|error| format!("无法发送界面命令：{error}"))?;
    process
        .stdin
        .flush()
        .map_err(|error| format!("无法刷新界面命令：{error}"))?;
    Ok(())
}

#[tauri::command]
fn set_panel_mode(app: AppHandle, mode: String) -> Result<(), String> {
    let window = app
        .get_webview_window("main")
        .ok_or_else(|| "找不到 say-pilot 主窗口".to_string())?;
    let (width, height) = if mode == "detail" {
        (440.0, 600.0)
    } else {
        (320.0, 44.0)
    };
    window
        .set_size(tauri::Size::Logical(tauri::LogicalSize::new(width, height)))
        .map_err(|error| format!("无法调整窗口大小：{error}"))?;
    window.show().map_err(|error| format!("无法显示窗口：{error}"))?;
    Ok(())
}

fn shutdown_bridge(state: &BridgeState) {
    let Ok(mut guard) = state.process.lock() else { return };
    let Some(mut process) = guard.take() else { return };
    let _ = process
        .stdin
        .write_all(b"{\"action\":\"close_window\"}\n");
    let _ = process.stdin.flush();
    drop(process.stdin);
    let _ = process.child.wait();
}

fn main() {
    tauri::Builder::default()
        .manage(BridgeState::default())
        .setup(|app| {
            let handle = app.handle().clone();
            let bridge = spawn_bridge(&handle).map_err(std::io::Error::other)?;
            let state = app.state::<BridgeState>();
            let mut process = state
                .process
                .lock()
                .map_err(|_| std::io::Error::other("语音后台状态锁已损坏"))?;
            *process = Some(bridge);
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![send_bridge_command, set_panel_mode])
        .build(tauri::generate_context!())
        .expect("say-pilot 桌面界面初始化失败")
        .run(|app, event| {
            if matches!(event, tauri::RunEvent::ExitRequested { .. }) {
                let state = app.state::<BridgeState>();
                shutdown_bridge(&state);
            }
        });
}
