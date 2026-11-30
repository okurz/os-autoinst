fn main() {
    let manifest_dir = std::env::var("CARGO_MANIFEST_DIR").unwrap();
    let root_dir = std::path::Path::new(&manifest_dir)
        .parent()
        .unwrap()
        .parent()
        .unwrap();
    let build_ppmclibs = root_dir.join("build/ppmclibs");
    let ppmclibs_str = build_ppmclibs.display().to_string();

    println!("cargo:rustc-link-search=native={}", ppmclibs_str);
    println!("cargo:rustc-link-lib=dylib=tinycv_legacy");
    println!("cargo:rustc-link-arg=-Wl,-rpath,{}", ppmclibs_str);
    println!("cargo:rerun-if-changed=build.rs");
}
