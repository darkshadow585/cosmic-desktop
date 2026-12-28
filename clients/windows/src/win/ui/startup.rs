//! Windows per-user Run registry integration for Launch on Windows Startup.
//! Uses `HKCU\Software\Microsoft\Windows\CurrentVersion\Run\Cosmic`
//! (zero admin privileges required, cleanly removed by `Uninstall.cmd`).

use std::path::PathBuf;

use windows::Win32::Foundation::ERROR_FILE_NOT_FOUND;
use windows::Win32::System::Registry::{
    HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_SET_VALUE, REG_SZ, RegCloseKey, RegCreateKeyW,
    RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
};
use windows::core::{PCWSTR, w};

use crate::ui_state::format_startup_command;

const RUN_SUBKEY: PCWSTR = w!("Software\\Microsoft\\Windows\\CurrentVersion\\Run");
const RUN_VALUE: PCWSTR = w!("Cosmic");
const LEGACY_RUN_VALUE: PCWSTR = w!("FreefallDesktop");

pub fn resolve_startup_exe() -> PathBuf {
    if let Ok(cur) = std::env::current_exe()
        && cur.file_name().and_then(|n| n.to_str()).is_some_and(|n| {
            n.eq_ignore_ascii_case("Cosmic.exe") || n.eq_ignore_ascii_case("FreefallDesktop.exe")
        })
    {
        return cur;
    }
    if let Some(local_app) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
        let cosmic = PathBuf::from(&local_app)
            .join("Programs")
            .join("Cosmic")
            .join("Cosmic.exe");
        if cosmic.is_file() {
            return cosmic;
        }
        let installed = PathBuf::from(local_app)
            .join("Programs")
            .join("Freefall Desktop")
            .join("FreefallDesktop.exe");
        if installed.is_file() {
            return installed;
        }
    }
    std::env::current_exe().unwrap_or_else(|_| PathBuf::from("Cosmic.exe"))
}

pub fn is_launch_on_startup_enabled() -> bool {
    let mut hkey = HKEY::default();
    let status = unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, RUN_SUBKEY, Some(0), KEY_QUERY_VALUE, &mut hkey) };
    if status.is_err() {
        return false;
    }
    let mut size: u32 = 0;
    let q = unsafe { RegQueryValueExW(hkey, RUN_VALUE, None, None, None, Some(&mut size)) };
    let enabled = q.is_ok() && size > 2;
    let legacy_enabled = if enabled {
        false
    } else {
        let mut lsize: u32 = 0;
        let lq = unsafe { RegQueryValueExW(hkey, LEGACY_RUN_VALUE, None, None, None, Some(&mut lsize)) };
        lq.is_ok() && lsize > 2
    };
    unsafe {
        let _ = RegCloseKey(hkey);
    }
    enabled || legacy_enabled
}

pub fn set_launch_on_startup(enable: bool) -> Result<bool, String> {
    if enable {
        let mut hkey = HKEY::default();
        let rc = unsafe { RegCreateKeyW(HKEY_CURRENT_USER, RUN_SUBKEY, &mut hkey) };
        if rc.is_err() {
            return Err(format!("Could not open Windows Startup registry key ({rc:?})."));
        }
        let cmd = format_startup_command(&resolve_startup_exe());
        let wide: Vec<u16> = cmd.encode_utf16().chain(std::iter::once(0)).collect();
        let bytes = unsafe { std::slice::from_raw_parts(wide.as_ptr() as *const u8, wide.len() * 2) };
        let set_rc = unsafe { RegSetValueExW(hkey, RUN_VALUE, Some(0), REG_SZ, Some(bytes)) };
        let _ = unsafe { RegDeleteValueW(hkey, LEGACY_RUN_VALUE) };
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        if set_rc.is_err() {
            return Err(format!("Could not write Windows Startup entry ({set_rc:?})."));
        }
        Ok(true)
    } else {
        let mut hkey = HKEY::default();
        let rc = unsafe { RegOpenKeyExW(HKEY_CURRENT_USER, RUN_SUBKEY, Some(0), KEY_SET_VALUE, &mut hkey) };
        if rc.is_err() {
            return Ok(false);
        }
        let del_rc = unsafe { RegDeleteValueW(hkey, RUN_VALUE) };
        let del_legacy = unsafe { RegDeleteValueW(hkey, LEGACY_RUN_VALUE) };
        unsafe {
            let _ = RegCloseKey(hkey);
        }
        if del_rc.is_err() && del_rc != ERROR_FILE_NOT_FOUND {
            return Err(format!("Could not remove Windows Startup entry ({del_rc:?})."));
        }
        if del_legacy.is_err() && del_legacy != ERROR_FILE_NOT_FOUND {
            return Err(format!("Could not remove legacy Windows Startup entry ({del_legacy:?})."));
        }
        Ok(false)
    }
}
