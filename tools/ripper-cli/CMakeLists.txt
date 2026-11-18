# Builds only the headless CLI of the CZN asset ripper (no SDL/GLEW/vcpkg needed).
cmake_minimum_required(VERSION 3.16)
project(CznRipperCLI LANGUAGES C CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>DLL")
set(R "${CMAKE_CURRENT_SOURCE_DIR}/../../vendor/ripper")
find_package(Threads REQUIRED)
add_executable(ChaosZeroNightmareRipper-CLI
  ${R}/cli/main_cli.cpp
  ${R}/archive/DataPack.cpp ${R}/archive/ArchiveBase.cpp ${R}/archive/SSRArchive.cpp ${R}/archive/CompositeArchive.cpp
  ${R}/parsers/SCTParser.cpp ${R}/parsers/DBParser.cpp ${R}/parsers/SCSPParser.cpp
  ${R}/libs/zstd/zstddeclib.c)
target_include_directories(ChaosZeroNightmareRipper-CLI PRIVATE ${R} ${R}/core ${R}/archive ${R}/parsers ${R}/libs ${R}/libs/zstd ${R}/libs/astc)
target_compile_options(ChaosZeroNightmareRipper-CLI PRIVATE $<$<COMPILE_LANGUAGE:CXX>:/utf-8 /bigobj>)
target_link_libraries(ChaosZeroNightmareRipper-CLI PRIVATE ${R}/libs/astc/astcenc-native-static.lib Threads::Threads Shell32)

# File lister built on the same archive code.
add_executable(czn-list ${CMAKE_CURRENT_SOURCE_DIR}/list_tree.cpp
  ${R}/archive/DataPack.cpp ${R}/archive/ArchiveBase.cpp ${R}/archive/SSRArchive.cpp ${R}/archive/CompositeArchive.cpp
  ${R}/parsers/SCTParser.cpp ${R}/parsers/DBParser.cpp ${R}/parsers/SCSPParser.cpp
  ${R}/libs/zstd/zstddeclib.c)
target_include_directories(czn-list PRIVATE ${R} ${R}/core ${R}/archive ${R}/parsers ${R}/libs ${R}/libs/zstd ${R}/libs/astc)
target_compile_options(czn-list PRIVATE $<$<COMPILE_LANGUAGE:CXX>:/utf-8 /bigobj>)
target_link_libraries(czn-list PRIVATE ${R}/libs/astc/astcenc-native-static.lib Threads::Threads)
