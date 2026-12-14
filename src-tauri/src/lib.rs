mod backend;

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
async fn start_backend(app: AppHandle) -> Result<(), String> {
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
                    let result = backend::lan_url()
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
            "quit" => {
                let app = app.clone();
                tauri::async_runtime::spawn_blocking(move || {
                    app.state::<Backend>().stop();
                    app.exit(0);
                });
            }
            _ => {}
        })
        .build(app)?;
    Ok(())
}

pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .plugin(
            tauri::plugin::Builder::<Wry>::new("navigation")
                .on_navigation(|_, url| {
                    matches!(
                        url.origin().ascii_serialization().as_str(),
                        "http://tauri.localhost"
                            | "http://127.0.0.1:8000"
                            | "http://localhost:8000"
                    )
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
                let in_library = window
                    .get_webview_window("main")
                    .and_then(|w| w.url().ok())
                    .is_some_and(|url| {
                        matches!(
                            url.origin().ascii_serialization().as_str(),
                            "http://127.0.0.1:8000" | "http://localhost:8000"
                        )
                    });
                if in_library {
                    let _ = window.hide();
                } else {
                    window.app_handle().exit(0);
                }
            }
        })
        .invoke_handler(tauri::generate_handler![
            start_backend,
            exit_startup,
            pick_folder,
            get_autostart,
            set_autostart,
            desktop_info
        ])
        .build(tauri::generate_context!())
        .expect("无法初始化映库桌面应用")
        .run(|app, event| {
            if matches!(event, tauri::RunEvent::Exit) {
                app.state::<Backend>().stop();
            }
        });
}
