fn main() {
    // dlopen/dlsym live in libc on current glibc and in libdl on older ones
    println!("cargo:rustc-link-lib=dylib=dl");
    println!("cargo:rerun-if-changed=build.rs");
}
