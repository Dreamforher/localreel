use std::{
    env,
    path::{Path, PathBuf},
    process::Command,
};

#[derive(serde::Serialize)]
pub struct Status {
    available: bool,
    binary_path: Option<PathBuf>,
    hint: &'static str,
}

fn detect(paths: impl IntoIterator<Item = PathBuf>) -> Status {
    let binary_path = paths
        .into_iter()
        .find(|p| p.extension().is_some_and(|e| e.eq_ignore_ascii_case("exe")) && p.is_file())
        .and_then(|p| p.canonicalize().ok());
    let available = binary_path.is_some();
    Status {
        available,
        binary_path,
        hint: if available {
            "已检测到 mpv"
        } else {
            "请将 mpv.exe 放入数据目录的 bin 文件夹，或设置 MPV_PATH 后重启映库。"
        },
    }
}

#[tauri::command]
pub fn desktop_mpv_status() -> Status {
    let data = env::var_os("APP_DATA_DIR")
        .map(PathBuf::from)
        .unwrap_or_else(|| "data".into());
    let local = if data.is_absolute() {
        Some(data)
    } else {
        crate::backend::project_root()
            .ok()
            .map(|root| root.join(data))
    };
    let path = env::var_os("PATH").unwrap_or_default();
    detect(
        env::var_os("MPV_PATH")
            .map(PathBuf::from)
            .into_iter()
            .chain(local.map(|p| p.join("bin/mpv.exe")))
            .chain(
                env::split_paths(&path)
                    .filter(|p| p.is_absolute())
                    .map(|p| p.join("mpv.exe")),
            ),
    )
}

fn command(
    binary: &Path,
    path: &Path,
    start_sec: f64,
    rate: f64,
    title: &str,
) -> Result<Command, String> {
    if !path.is_absolute() || !path.is_file() {
        return Err("影片路径无效，请检查本地文件。".into());
    }
    if !start_sec.is_finite()
        || start_sec < 0.0
        || !(0.01..=100.0).contains(&rate)
        || title.contains('\0')
    {
        return Err("播放参数无效".into());
    }
    let mut cmd = Command::new(binary);
    cmd.arg("--hwdec=auto")
        .arg(format!("--start={start_sec}"))
        .arg(format!("--speed={rate}"))
        .arg(format!("--force-media-title={title}"))
        .arg("--")
        .arg(path);
    Ok(cmd)
}

#[tauri::command(rename_all = "snake_case")]
pub fn desktop_mpv_play(
    path: PathBuf,
    start_sec: f64,
    rate: f64,
    title: String,
) -> Result<(), String> {
    let status = desktop_mpv_status();
    let binary = status.binary_path.ok_or(status.hint)?;
    command(&binary, &path, start_sec, rate, &title)?
        .spawn()
        .map_err(|e| format!("无法启动 mpv：{e}"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn separate_arguments() {
        let exe = env::current_exe().unwrap();
        let cmd = command(&exe, &exe, 12.5, 1.25, "电影 & --fullscreen").unwrap();
        let args: Vec<_> = cmd.get_args().collect();
        assert_eq!(
            args[..5],
            [
                "--hwdec=auto",
                "--start=12.5",
                "--speed=1.25",
                "--force-media-title=电影 & --fullscreen",
                "--"
            ]
        );
        assert_eq!(args[5], exe.as_os_str());
    }
    #[test]
    fn invalid_inputs() {
        let exe = env::current_exe().unwrap();
        for path in [
            exe.parent().unwrap(),
            Path::new("--help"),
            &exe.with_extension("missing"),
        ] {
            assert!(command(&exe, path, 0., 1., "").is_err());
        }
        assert!(command(&exe, &exe, f64::NAN, 1., "").is_err());
        assert!(command(&exe, &exe, 0., 0., "").is_err());
    }
    #[test]
    fn detection_falls_back() {
        let exe = env::current_exe().unwrap();
        let missing = exe.with_extension("missing.exe");
        let status = detect([missing.clone()]);
        assert!(!status.available && status.hint.contains("MPV_PATH"));
        assert_eq!(
            detect([missing, exe.clone()]).binary_path,
            exe.canonicalize().ok()
        );
    }
}
