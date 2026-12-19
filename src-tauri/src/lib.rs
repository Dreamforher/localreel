mod backend;
mod mpv;

use backend::Backend;
use tauri::{
    menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    AppHandle, Emitter, Manager, WebviewWindow, WindowEvent, Wry,
};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_window_state::StateFlags;

#[tauri::command]
async fn start_backend(app: AppHandle) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || app.state::<Backend>().start())
        .await
        .map_err(|e| e.to_string())?
}

#[tauri::command]
fn exit_startup(app: AppHandle) {
    app.exit(0);
}

#[tauri::command]
async fn pick_folder(window: WebviewWindow) -> Result<Option<String>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        window
            .dialog()
            .file()
            .set_parent(&window)
            .set_title("选择影片目录")
            .blocking_pick_folder()
            .map(|path| {
                path.into_path()
                    .map(|p| p.to_string_lossy().into_owned())
                    .map_err(|e| e.to_string())
            })
            .transpose()
    })
    .await
    .map_err(|e| e.to_string())?
}

#[tauri::command]
fn close_to_tray(app: AppHandle, enabled: Option<bool>) -> Result<bool, String> {
    let dir = app.path().app_config_dir().map_err(|e| e.to_string())?;
    let path = dir.join("close-to-tray");
    if let Some(value) = enabled {
        std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
        std::fs::write(path, value.to_string()).map_err(|e| e.to_string())?;
        return Ok(value);
    }
    Ok(tray_enabled(std::fs::read_to_string(path).ok().as_deref()))
}

fn tray_enabled(saved: Option<&str>) -> bool {
    saved == Some("true")
}

#[test]
fn only_explicit_opt_in_closes_to_tray() {
    assert!(!tray_enabled(None));
    assert!(!tray_enabled(Some("false")));
    assert!(!tray_enabled(Some("true\n")));
    assert!(!tray_enabled(Some("")));
    assert!(tray_enabled(Some("true")));
}

#[tauri::command]
fn get_autostart(app: AppHandle) -> Result<bool, String> {
    app.autolaunch().is_enabled().map_err(|e| e.to_string())
}

#[tauri::command]
fn set_autostart(app: AppHandle, enabled: bool) -> Result<bool, String> {
    let manager = app.autolaunch();
    if enabled {
        manager.enable()
    } else {
        manager.disable()
    }
    .map_err(|e| e.to_string())?;
    let actual = get_autostart(app.clone())?;
    app.state::<CheckMenuItem<Wry>>()
        .set_checked(actual)
        .map_err(|e| e.to_string())?;
    app.emit("autostart-changed", actual)
        .map_err(|e| e.to_string())?;
    Ok(actual)
}

#[derive(serde::Serialize)]
struct DesktopInfo {
    desktop: bool,
    version: &'static str,
}

#[tauri::command]
fn desktop_info() -> DesktopInfo {
    DesktopInfo {
        desktop: true,
        version: env!("CARGO_PKG_VERSION"),
    }
}

fn show(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn quit(app: &AppHandle) {
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        app.state::<Backend>().stop();
        app.exit(0);
    });
}

fn tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "打开映库", true, None::<&str>)?;
    let copy = MenuItem::with_id(app, "copy", "复制局域网地址", true, None::<&str>)?;
    let auto = CheckMenuItem::with_id(
        app,
        "auto",
        "开机自启动",
        true,
        get_autostart(app.clone()).unwrap_or(false),
        None::<&str>,
    )?;
    let separator = PredefinedMenuItem::separator(app)?;
    let exit = MenuItem::with_id(app, "quit", "彻底退出", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &copy, &auto, &separator, &exit])?;
    app.manage(auto);
    TrayIconBuilder::new()
        .icon(app.default_window_icon().unwrap().clone())
        .tooltip("映库 · Rasbora")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    ..
                } | TrayIconEvent::DoubleClick {
                    button: MouseButton::Left,
                    ..
                }
            ) {
                show(tray.app_handle());
            }
        })
        .on_menu_event(|app, event| match event.id.as_ref() {
            "open" => show(app),
            "copy" => {
                let app = app.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    let result = backend::lan_url(app.state::<Backend>().port())
                        .ok_or("未找到可用的局域网地址，请检查网络连接。")
                        .and_then(|url| {
                            arboard::Clipboard::new()
                                .and_then(|mut c| c.set_text(url))
                                .map_err(|_| "无法写入剪贴板。")
                        });
                    if let Err(error) = result {
                        app.dialog().message(error).title("复制失败").show(|_| {});
                    }
                });
            }
            "auto" => {
                let item = app.state::<CheckMenuItem<Wry>>();
                if let Ok(enabled) = item.is_checked() {
                    if let Err(error) = set_autostart(app.clone(), enabled) {
                        let _ = item.set_checked(!enabled);
                        app.dialog()
                            .message(error)
                            .title("无法设置开机自启动")
                            .show(|_| {});
                    }
                }
            }
            "quit" => quit(app),
            _ => {}
        })
        .build(app)?;
    Ok(())
}

fn log_failure(error: impl std::fmt::Display) {
    use std::io::Write;
    let path = std::env::temp_dir().join("rasbora-desktop-crash.log");
    if let Ok(mut file) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
    {
        let _ = writeln!(
            file,
            "{:?} v{} {error}",
            std::time::SystemTime::now(),
            env!("CARGO_PKG_VERSION")
        );
    }
}

fn configure_webview() -> std::io::Result<()> {
    // WebView2 needs to create its own profile lock. Keep it alongside the
    // writable library instead of relying on access to LocalAppData.
    if std::env::var_os("WEBVIEW2_USER_DATA_FOLDER").is_none() {
        let root = backend::project_root().map_err(std::io::Error::other)?;
        let profile = root
            .join(std::env::var_os("APP_DATA_DIR").unwrap_or_else(|| "data".into()))
            .join("webview2");
        std::fs::create_dir_all(&profile)?;
        std::env::set_var("WEBVIEW2_USER_DATA_FOLDER", dunce::canonicalize(profile)?);
    }
    Ok(())
}

pub fn run() {
    let previous = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        log_failure(info);
        previous(info);
    }));
    if let Err(error) = configure_webview() {
        log_failure(format_args!(
            "WebView2 profile unavailable, using default: {error}"
        ));
    }
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .plugin(
            tauri::plugin::Builder::<Wry>::new("navigation")
                .js_init_script("window.__RASBORA_DESKTOP__ = true;")
                .on_navigation(|view, url| {
                    url.origin().ascii_serialization() == "http://tauri.localhost"
                        || view.state::<Backend>().accepts(url)
                })
                .build(),
        )
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::Builder::new().build())
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED)
                .build(),
        )
        .manage(Backend::default())
        .setup(|app| Ok(tray(app.handle())?))
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                let _ = window.hide();
                let in_library = window
                    .get_webview_window("main")
                    .and_then(|w| w.url().ok())
                    .is_some_and(|url| window.state::<Backend>().accepts(&url));
                if !in_library || !close_to_tray(window.app_handle().clone(), None).unwrap_or(false)
                {
                    quit(window.app_handle());
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            start_backend,
            exit_startup,
            pick_folder,
            close_to_tray,
            get_autostart,
            set_autostart,
            desktop_info,
            mpv::desktop_mpv_status,
            mpv::desktop_mpv_play
        ])
        .build(tauri::generate_context!())
        .unwrap_or_else(|error| {
            log_failure(format_args!("无法初始化映库桌面应用：{error}"));
            std::process::exit(1);
        });
    app.run(|app, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            app.state::<Backend>().stop();
        }
    });
}

#[test]
fn remote_patterns_match_dynamic_loopback_ports() {
    let acl: serde_json::Value =
        serde_json::from_str(include_str!("../capabilities/default.json")).unwrap();
    let patterns: Vec<tauri::utils::url::UrlPattern> =
        serde_json::from_value(acl["remote"]["urls"].clone()).unwrap();
    let matches = |url: &str| {
        patterns
            .iter()
            .any(|pattern| pattern.test(&url.parse().unwrap()))
    };
    assert!(matches("http://127.0.0.1:8000/"));
    assert!(matches("http://127.0.0.1:54123/library"));
    assert!(matches("http://localhost:54123/"));
    assert!(!matches("http://192.168.1.1:8000/"));
}
