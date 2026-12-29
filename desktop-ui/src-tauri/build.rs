use std::{env, fs, path::PathBuf};

const FALLBACK_ICON_PNG: &[u8] = &[
    137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82,
    0, 0, 0, 1, 0, 0, 0, 1, 8, 6, 0, 0, 0, 31, 21, 196, 137, 0, 0,
    0, 13, 73, 68, 65, 84, 120, 156, 99, 40, 126, 240, 159, 1, 0, 6,
    111, 2, 83, 237, 11, 245, 227, 0, 0, 0, 0, 73, 69, 78, 68, 174,
    66, 96, 130,
];

fn ensure_icon() {
    let icon = PathBuf::from(env::var_os("CARGO_MANIFEST_DIR").expect("manifest path"))
        .join("icons")
        .join("icon.png");
    if let Some(parent) = icon.parent() {
        fs::create_dir_all(parent).expect("create Tauri icon directory");
    }
    fs::write(icon, FALLBACK_ICON_PNG).expect("write fallback Tauri icon");
}

fn main() {
    ensure_icon();
    tauri_build::build();
}
