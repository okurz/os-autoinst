project(ppmclibs LANGUAGES NONE)
cmake_minimum_required(VERSION 3.17.0)

# The Perl API lives in tinycv.pm and binds the Rust image core through
# FFI::Platypus; no C or C++ wrapper is compiled here any more.

# find perl
find_program(PERL_PATH perl)
if (NOT PERL_PATH)
    message(FATAL_ERROR "Unable to find perl.")
endif ()
message(STATUS "Perl executable: ${PERL_PATH}")

# re-run CMake if the Perl binary changes
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${PERL_PATH}")

# find directory to install the tinycv Perl module and its core library to
set(PERL_INSTALL_CONFIGURATION_VARIABLE "installvendorarch"
    CACHE STRING "Perl configuration variable to query for the tinycv install directory")
execute_process(
    COMMAND "${PERL_PATH}" "-V:${PERL_INSTALL_CONFIGURATION_VARIABLE}"
    OUTPUT_VARIABLE PERL_INSTALL_VENDORARCH
)
if (PERL_INSTALL_VENDORARCH MATCHES "${PERL_INSTALL_CONFIGURATION_VARIABLE}='(.*)';")
    set(PERL_INSTALL_VENDORARCH "${CMAKE_MATCH_1}")
    message(STATUS "Detected Perl ${PERL_INSTALL_CONFIGURATION_VARIABLE} (for tinycv): ${PERL_INSTALL_VENDORARCH}")
else ()
    message(FATAL_ERROR "Unable to detect Perl ${PERL_INSTALL_CONFIGURATION_VARIABLE} (for tinycv).")
endif ()

find_program(CARGO_PATH cargo)
if (NOT CARGO_PATH)
    message(FATAL_ERROR "Unable to find cargo for the tinycv image core.")
endif ()

set(rust_target_dir "${CMAKE_CURRENT_SOURCE_DIR}/../rust/target")
set(rust_core_lib "${rust_target_dir}/release/libos_autoinst_core.so")
# cargo decides what to rebuild, so the step runs on every build instead of
# mirroring the Rust dependency graph in CMake
add_custom_target(rust-image-core ALL
    COMMENT "Building Rust tinycv image core"
    COMMAND "${CARGO_PATH}" build --release --offline -p os-autoinst-core
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/../rust"
    BYPRODUCTS "${rust_core_lib}"
)
add_custom_target(tinycv DEPENDS rust-image-core)

# install the native library next to the Perl code
install(FILES "${rust_core_lib}" DESTINATION "${PERL_INSTALL_VENDORARCH}/auto/tinycv")
install(FILES "${CMAKE_CURRENT_SOURCE_DIR}/tinycv.pm" DESTINATION "${PERL_INSTALL_VENDORARCH}")
