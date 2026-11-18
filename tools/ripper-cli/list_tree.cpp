// Lists every file in a CZN pack (data.pack or manifest.ssra) as "size<TAB>path", one per line.
// Usage: czn-list <pack> > files.tsv
#include "IArchive.hpp"
#include "FileTree.hpp"

#include <atomic>
#include <cstdio>
#include <iostream>
#include <string>
#include <variant>

static void Walk(const Core::FileNode& node, uint64_t& count)
{
    if (std::holds_alternative<Core::FileInfo>(node.data))
    {
        std::printf("%llu\t%s\n", static_cast<unsigned long long>(std::get<Core::FileInfo>(node.data).size),
                    node.full_path.c_str());
        ++count;
        return;
    }
    for (const auto& child : std::get<Core::FolderInfo>(node.data).children)
        Walk(child, count);
}

int wmain(int argc, wchar_t** argv)
{
    if (argc != 2)
    {
        std::cerr << "usage: czn-list <data.pack | manifest.ssra>\n";
        return 1;
    }
    try
    {
        auto archive = IArchive::Create(argv[1]);
        if (!archive)
        {
            std::cerr << "could not open pack\n";
            return 2;
        }
        std::atomic<float> progress = 0.f;
        archive->Scan(progress);
        uint64_t count = 0;
        Walk(archive->GetFileTree(), count);
        std::cerr << count << " files\n";
    }
    catch (const std::exception& e)
    {
        std::cerr << "error: " << e.what() << "\n";
        return 3;
    }
    return 0;
}
