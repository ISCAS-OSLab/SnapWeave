// SPDX-License-Identifier: Apache-2.0
// Standalone XFS/FIEMAP manifest builder. Inputs must be immutable snapshots.
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iostream>
#include <limits>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>
#include <cerrno>
#include <fcntl.h>
#include <linux/fiemap.h>
#include <linux/fs.h>
#include <linux/magic.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <unistd.h>

namespace fs = std::filesystem;
using U = std::uint64_t;
constexpr U page = 4096, mib = 1024 * 1024;
struct Extent { U logical, physical, length; std::size_t source; };
struct Canonical { U begin, end, logical; std::size_t source; };
struct Region { U gpa, length, offset; };
struct Overlay { U gpa, length, offset; std::size_t source; };
struct IndexKey { U start, end, offset; std::uint32_t source, rank; };
std::string quote(const std::string& s);

std::string lookup_layout(std::string selected) {
    if (selected == "auto") {
        std::ifstream parameter("/sys/module/snapweave/parameters/lookup_btree");
        std::string value;
        if (parameter >> value) selected = value == "Y" || value == "1" ? "tree" : "array";
        else selected = "tree";
    }
    if (selected != "array" && selected != "tree") throw std::runtime_error("lookup layout must be auto, array or tree");
    return selected;
}

std::string pack_index(std::vector<IndexKey> sorted, const std::string& layout,
                       const fs::path& output = {}, bool relative = false) {
    if (sorted.size() > 262144) throw std::runtime_error("too many index entries");
    const auto count = static_cast<std::uint32_t>(sorted.size());
    for (std::uint32_t i=0; i<count; ++i) {
        auto& e=sorted[i];
        if (e.end <= e.start || e.start % page || e.end % page || e.offset % page ||
            e.source >= 64 || (i && e.start < sorted[i-1].end) || e.offset > UINT64_MAX-(e.end-e.start))
            throw std::runtime_error("invalid offline index entry");
        e.rank=i;
    }
    std::vector<IndexKey> keys;
    if (layout == "array") keys=std::move(sorted);
    else {
        const std::size_t nodes=(count+2)/3;
        keys.assign(nodes*3, IndexKey{0,0,0,0,count});
        std::size_t cursor=0;
        std::function<void(std::size_t)> fill=[&](std::size_t node) {
            if (node>=nodes) return;
            for (std::size_t k=0;k<3;++k) {
                fill(node*4+1+k);
                if (cursor<count) keys[node*3+k]=sorted[cursor++];
            }
            fill(node*4+4);
        };
        fill(0);
        if (cursor!=count) throw std::runtime_error("offline tree lost entries");
    }
    std::string raw; raw.reserve(keys.size()*20);
    auto field=[&](U v, unsigned bytes) {
        for (unsigned i=0;i<bytes;++i) raw+=static_cast<char>((v>>(8*i))&255);
    };
    for (const auto& e : keys) {
        for (U bytes : {e.start, e.end - e.start, e.offset}) {
            U pages = bytes / page;
            if (pages > UINT32_MAX) throw std::runtime_error("page field overflow");
            field(pages, 4);
        }
        field(e.source, 4);
        field(e.rank, 4);
    }
    if (!output.empty()) {
        int fd=open(output.c_str(),O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC|O_NOFOLLOW,0644);
        if(fd<0) throw std::runtime_error("create index " + output.string()+": "+std::strerror(errno));
        if(fchmod(fd,0644)) { close(fd); throw std::runtime_error("index permissions failed"); }
        std::size_t done=0;
        while(done<raw.size()) {
            ssize_t n=write(fd,raw.data()+done,raw.size()-done);
            if(n<0 && errno==EINTR) continue;
            if(n<=0) { close(fd); throw std::runtime_error("write index failed: "+output.string()); }
            done+=n;
        }
        if(close(fd)) throw std::runtime_error("close index failed: "+output.string());
        return "{\"format\":\"lineage-index-file/v2\",\"layout\":"+quote(layout)+
            ",\"count\":"+std::to_string(count)+",\"bytes\":"+std::to_string(raw.size())+
            ",\"path\":"+quote((relative?output.filename():fs::absolute(output)).string())+"}";
    }
    // Legacy stdout-only packer, retained for explicit old-format tooling.
    static constexpr char digits[]="0123456789abcdef";
    std::string hex; hex.reserve(raw.size()*2);
    for(unsigned char b:raw) { hex+=digits[b>>4]; hex+=digits[b&15]; }
    return "{\"format\":\"lineage-index/v2\",\"layout\":\""+layout+"\",\"count\":"+std::to_string(count)+",\"data_hex\":\""+hex+"\"}";
}
struct File {
    int fd;
    std::string path;
    struct stat initial{};
    explicit File(const fs::path& p) : fd(-1), path(fs::canonical(p).string()) {
        fd = open(path.c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW);
        if (fd < 0) throw std::runtime_error("open " + path + ": " + std::strerror(errno));
        if (fstat(fd, &initial) || !S_ISREG(initial.st_mode) || initial.st_size <= 0) {
            close(fd); fd = -1;
            throw std::runtime_error("not a nonempty regular file: " + path);
        }
    }
    ~File() { if (fd >= 0) close(fd); }
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    void unchanged() const {
        struct stat now{};
        if (fstat(fd, &now) || now.st_size != initial.st_size ||
            now.st_mtim.tv_sec != initial.st_mtim.tv_sec ||
            now.st_mtim.tv_nsec != initial.st_mtim.tv_nsec ||
            now.st_ctim.tv_sec != initial.st_ctim.tv_sec ||
            now.st_ctim.tv_nsec != initial.st_ctim.tv_nsec)
            throw std::runtime_error("snapshot changed during construction: " + path);
    }
};
U add(U a, U b) {
    if (b > std::numeric_limits<U>::max() - a) throw std::runtime_error("integer overflow");
    return a + b;
}
U number(const std::string& s) {
    if (s.empty() || s.find_first_not_of("0123456789") != std::string::npos)
        throw std::runtime_error("expected unsigned integer: " + s);
    return std::stoull(s);
}
std::string quote(const std::string& s) {
    std::ostringstream out;
    out << '"';
    const char* hex = "0123456789abcdef";
    for (unsigned char c : s) {
        if (c == '"' || c == '\\') out << '\\' << char(c);
        else if (c < 32 || c >= 127) {
            // Linux paths are bytes; require ASCII for unambiguous Python parity.
            if (c >= 127) throw std::runtime_error("non-ASCII snapshot path unsupported");
            out << "\\u00" << hex[c >> 4] << hex[c & 15];
        } else out << char(c);
    }
    return out.str() + '"';
}
std::vector<Extent> query(const File& f, std::size_t source) {
    struct statfs filesystem{};
    if (fstatfs(f.fd, &filesystem) || filesystem.f_type != XFS_SUPER_MAGIC)
        throw std::runtime_error("source must be on XFS: " + f.path);
    if (filesystem.f_bsize != page) throw std::runtime_error("requires 4-KiB XFS blocks");
    constexpr unsigned capacity = 1024;
    // Allocate aligned storage for the flexible-array ioctl structure.
    std::vector<U> storage((sizeof(struct fiemap) + capacity * sizeof(struct fiemap_extent) + 7) / 8);
    auto* fm = reinterpret_cast<struct fiemap*>(storage.data());
    std::vector<Extent> result;
    U start = 0, size = static_cast<U>(f.initial.st_size);
    while (start < size) {
        std::fill(storage.begin(), storage.end(), 0);
        fm->fm_start = start;
        fm->fm_length = size - start;
        fm->fm_flags = FIEMAP_FLAG_SYNC;
        fm->fm_extent_count = capacity;
        if (ioctl(f.fd, FS_IOC_FIEMAP, fm) < 0)
            throw std::runtime_error("FIEMAP " + f.path + ": " + std::strerror(errno));
        if (fm->fm_mapped_extents > capacity) throw std::runtime_error("invalid FIEMAP count");
        if (!fm->fm_mapped_extents) break;
        U next = start;
        for (unsigned i = 0; i < fm->fm_mapped_extents; ++i) {
            const auto& e = fm->fm_extents[i];
            constexpr unsigned allowed = FIEMAP_EXTENT_LAST | FIEMAP_EXTENT_SHARED;
            if (e.fe_flags & ~allowed)
                throw std::runtime_error("unsupported/unresolved FIEMAP flags on " + f.path);
            U end = add(e.fe_logical, e.fe_length);
            add(e.fe_physical, e.fe_length);
            if (!e.fe_length || e.fe_logical < next || end > size ||
                e.fe_logical % page || e.fe_physical % page || e.fe_length % page)
                throw std::runtime_error("nonlinear, overlapping, or unaligned extent: " + f.path);
            result.push_back({e.fe_logical, e.fe_physical, e.fe_length, source});
            next = end;
        }
        if (next <= start) throw std::runtime_error("FIEMAP made no progress");
        start = next;
        if (fm->fm_extents[fm->fm_mapped_extents - 1].fe_flags & FIEMAP_EXTENT_LAST) break;
    }
    f.unchanged();
    return result;
}
std::vector<Canonical> canonicalize(const std::vector<Extent>& flat) {
    struct Event { U pos; std::size_t index; bool enter; };
    std::vector<Event> events;
    for (std::size_t i = 0; i < flat.size(); ++i) {
        events.push_back({flat[i].physical, i, true});
        events.push_back({add(flat[i].physical, flat[i].length), i, false});
    }
    std::sort(events.begin(), events.end(), [](const Event& a, const Event& b) { return a.pos < b.pos; });
    auto compare = [&flat](std::size_t a, std::size_t b) {
        const auto& x = flat[a]; const auto& y = flat[b];
        return std::tie(x.source, x.logical, x.physical, a) < std::tie(y.source, y.logical, y.physical, b);
    };
    std::set<std::size_t, decltype(compare)> active(compare);
    std::vector<Canonical> out;
    for (std::size_t i = 0; i < events.size();) {
        U pos = events[i].pos;
        do {
            auto e = events[i++];
            if (e.enter) active.insert(e.index); else active.erase(e.index);
        } while (i < events.size() && events[i].pos == pos);
        if (i == events.size() || active.empty()) continue;
        const auto& owner = flat[*active.begin()];
        Canonical c{pos, events[i].pos, owner.logical + pos - owner.physical, owner.source};
        if (!out.empty() && out.back().end == c.begin && out.back().source == c.source &&
            out.back().logical + out.back().end - out.back().begin == c.logical) out.back().end = c.end;
        else out.push_back(c);
    }
    return out;
}
std::vector<Overlay> overlays(const std::vector<Extent>& extents,
                             const std::vector<Canonical>& canon, const std::vector<Region>& regions) {
    std::vector<Overlay> out;
    for (const auto& e : extents) {
        U pos = e.physical, end = add(pos, e.length);
        auto it = std::upper_bound(canon.begin(), canon.end(), pos,
            [](U p, const Canonical& c) { return p < c.begin; });
        if (it != canon.begin()) --it;
        while (pos < end) {
            while (it != canon.end() && it->end <= pos) ++it;
            if (it == canon.end() || it->begin > pos) throw std::runtime_error("canonical map gap");
            U stop = std::min(end, it->end);
            if (it->source != e.source) {
                U logical = e.logical + pos - e.physical, length = stop - pos, covered = 0;
                for (const auto& r : regions) {
                    U lo = std::max(logical, r.offset), hi = std::min(logical + length, r.offset + r.length);
                    if (lo >= hi) continue;
                    out.push_back({r.gpa + lo - r.offset, hi - lo,
                        it->logical + pos - it->begin + lo - logical, it->source});
                    covered += hi - lo;
                }
                if (covered != length) throw std::runtime_error("file range outside RAM regions");
            }
            pos = stop;
        }
    }
    std::sort(out.begin(), out.end(), [](const Overlay& a, const Overlay& b) { return a.gpa < b.gpa; });
    std::vector<Overlay> merged;
    for (const auto& o : out) {
        if (!merged.empty() && merged.back().gpa + merged.back().length == o.gpa &&
            merged.back().source == o.source && merged.back().offset + merged.back().length == o.offset)
            merged.back().length += o.length;
        else merged.push_back(o);
    }
    return merged;
}
void write_file(const fs::path& p, const std::string& data) {
    std::ofstream stream(p, std::ios::binary);
    stream.exceptions(std::ios::failbit | std::ios::badbit);
    stream << data << '\n';
}
int main(int argc, char** argv) try {
    if ((argc==3 || argc==4) && std::string(argv[1])=="--pack-index") {
        auto layout=lookup_layout(argv[2]);
        U count;
        if (!(std::cin>>count) || count>262144) throw std::runtime_error("invalid index count");
        std::vector<IndexKey> keys;
        for (U i=0;i<count;++i) {
            IndexKey e{};
            if (!(std::cin>>e.start>>e.end>>e.source>>e.offset)) throw std::runtime_error("truncated index input");
            keys.push_back(e);
        }
        std::cout<<pack_index(std::move(keys),layout,argc==4?fs::path(argv[3]):fs::path{})<<'\n';
        return 0;
    }
    std::vector<fs::path> inputs;
    fs::path destination, index_dir;
    U low = 3072 * mib, gap = 1024 * mib;
    bool stdout_mode = false;
    std::string layout="auto";
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--help") {
            std::cout << "build_manifest_cpp --memory-file PATH [--memory-file PATH ...] "
                         "(--output-dir NEW_DIR | --stdout --index-dir EMPTY_DIR) [--low-memory-mib 3072] [--mmio-gap-mib 1024] [--lookup-layout auto|array|tree]\n"
                         "Immutable, equal-sized, page-aligned XFS files on the same device required.\n";
            return 0;
        }
        if (arg == "--stdout") { stdout_mode = true; continue; }
        if (i + 1 == argc) throw std::runtime_error("missing argument for " + arg);
        std::string value = argv[++i];
        if (arg == "--memory-file") inputs.emplace_back(value);
        else if (arg == "--lookup-layout") layout=value;
        else if (arg == "--output-dir") destination = value;
        else if (arg == "--index-dir") index_dir = value;
        else if (arg == "--low-memory-mib" || arg == "--mmio-gap-mib") {
            U n = number(value);
            if (n > std::numeric_limits<U>::max() / mib) throw std::runtime_error("MiB overflow");
            (arg == "--low-memory-mib" ? low : gap) = n * mib;
        } else throw std::runtime_error("unknown option: " + arg);
    }
    if (sysconf(_SC_PAGESIZE) != page || inputs.size() < 2 || stdout_mode == !destination.empty())
        throw std::runtime_error("requires >=2 inputs, 4-KiB pages, and exactly one output mode; see --help");
    layout=lookup_layout(layout);
    if(stdout_mode && index_dir.empty()) throw std::runtime_error("--stdout requires --index-dir for binary payloads");
    if(!stdout_mode && !index_dir.empty()) throw std::runtime_error("--index-dir is only for --stdout");
    if(!stdout_mode) index_dir=destination;
    if (inputs.size()>64) throw std::runtime_error("too many source files");
    std::vector<std::unique_ptr<File>> files;
    std::set<std::pair<dev_t, ino_t>> identities;
    for (const auto& p : inputs) {
        auto f = std::make_unique<File>(p);
        if (f->initial.st_size % page || !identities.emplace(f->initial.st_dev, f->initial.st_ino).second)
            throw std::runtime_error("duplicate inode or unaligned size");
        if (!files.empty() && (f->initial.st_dev != files[0]->initial.st_dev || f->initial.st_size != files[0]->initial.st_size))
            throw std::runtime_error("sources must have equal sizes and share a filesystem device");
        files.push_back(std::move(f));
    }
    U size = files[0]->initial.st_size;
    low = std::min(low, size);
    if (!low || low % page || gap % page) throw std::runtime_error("invalid RAM layout");
    std::vector<Region> regions{{0, low, 0}};
    if (low < size) { U high = add(low, gap); add(high, size - low); regions.push_back({high, size-low, low}); }
    auto started = std::chrono::steady_clock::now();
    std::vector<std::vector<Extent>> extents;
    std::vector<Extent> flat;
    for (std::size_t i=0; i<files.size(); ++i) {
        extents.push_back(query(*files[i], i));
        flat.insert(flat.end(), extents.back().begin(), extents.back().end());
    }
    auto queried = std::chrono::steady_clock::now();
    auto canon = canonicalize(flat);
    auto indexed = std::chrono::steady_clock::now();
    if(stdout_mode) {
        // The unprivileged caller owns this empty directory and can remove
        // root-created payloads after persisting them to the run bundle.
        if(!fs::is_directory(index_dir) || !fs::is_empty(index_dir))
            throw std::runtime_error("--index-dir must be an existing empty directory");
    } else {
        if(!fs::create_directory(index_dir)) throw std::runtime_error("output directory exists");
        fs::permissions(index_dir,fs::perms::owner_all|fs::perms::group_read|fs::perms::group_exec|fs::perms::others_read|fs::perms::others_exec);
    }
    std::ostringstream sources, region_json;
    sources << '['; region_json << '[';
    for (std::size_t i=0; i<files.size(); ++i) { if(i) sources << ','; sources << quote(files[i]->path); }
    sources << ']';
    for (std::size_t i=0; i<regions.size(); ++i) {
        if(i) region_json << ',';
        auto r=regions[i]; region_json << "{\"gpa\":" << r.gpa << ",\"length\":" << r.length << ",\"file_offset\":" << r.offset << '}';
    }
    region_json << ']';
    std::vector<std::string> manifests, runtime_manifests;
    std::ostringstream targets;
    targets << '[';
    for (std::size_t i=0; i<files.size(); ++i) {
        auto ranges=overlays(extents[i], canon, regions);
        U redirected=0;
        std::ostringstream m;
        m << "{\"format\":\"reflink-folio/v1\",\"mapping_mode\":\"reflink-folio\",\"sources\":[";
        for (std::size_t j=0;j<files.size();++j) { if(j)m<<','; m<<"{\"path\":"<<quote(files[j]->path)<<'}'; }
        m << "],\"regions\":[";
        for (std::size_t j=0;j<regions.size();++j) {
            if(j)m<<',';
            auto r=regions[j];
            std::vector<IndexKey> index_keys;
            for (auto o:ranges) {
                U lo=std::max(o.gpa,r.gpa), hi=std::min(o.gpa+o.length,r.gpa+r.length);
                if (lo<hi) index_keys.push_back({lo-r.gpa,hi-r.gpa,o.offset+lo-o.gpa,static_cast<std::uint32_t>(o.source),0});
            }
            auto index_path=index_dir/("source-"+std::to_string(i)+"-region-"+std::to_string(j)+".idx");
            m<<"{\"gpa\":"<<r.gpa<<",\"length\":"<<r.length<<",\"default\":{\"source\":"<<i<<",\"source_offset\":"<<r.offset<<"},\"lookup_index\":"<<pack_index(std::move(index_keys),layout,index_path,!stdout_mode)<<'}';
        }
        runtime_manifests.push_back(m.str()+"],\"analysis_file\":"+
            quote("source-"+std::to_string(i)+"-reflink-folio.analysis.json")+"}");
        m << "],\"overlays\":[";
        for (std::size_t j=0;j<ranges.size();++j) {
            if(j)m<<',';
            auto o=ranges[j]; redirected+=o.length;
            m<<"{\"gpa\":"<<o.gpa<<",\"length\":"<<o.length<<",\"source\":"<<o.source<<",\"source_offset\":"<<o.offset<<'}';
        }
        m << "]}"; manifests.push_back(m.str());
        if(i)targets<<',';
        targets<<"{\"path\":"<<quote(files[i]->path)<<",\"source_index\":"<<i<<",\"allocated_extent_count\":"<<extents[i].size()
               <<",\"redirected_bytes\":"<<redirected<<",\"redirected_ranges\":"<<ranges.size();
        if(!stdout_mode) targets<<",\"manifest\":"<<quote(fs::absolute(destination/ ("source-"+std::to_string(i)+"-reflink-folio.json")).string());
        targets<<'}';
    }
    targets << ']';
    for (const auto& f : files) f->unchanged();
    std::ostringstream catalog;
    catalog<<"{\"format\":\"reflink-folio-catalog/v1\",\"page_size\":"<<page<<",\"snapshot_file_size\":"<<size
           <<",\"regions\":"<<region_json.str()<<",\"sources\":"<<sources.str()<<",\"canonical_physical_ranges\":"<<canon.size()<<",\"targets\":"<<targets.str()<<'}';
    auto finished=std::chrono::steady_clock::now();
    auto ms=[](auto a, auto b){return std::chrono::duration<double,std::milli>(b-a).count();};
    std::cerr<<"FIEMAP_ms="<<ms(started,queried)<<" canonical_ms="<<ms(queried,indexed)<<" manifests_and_json_ms="<<ms(indexed,finished)<<'\n';
    if(stdout_mode) {
        std::cout<<"{\"manifests\":[";
        for(std::size_t i=0;i<manifests.size();++i) { if(i)std::cout<<','; std::cout<<manifests[i]; }
        std::cout<<"],\"catalog\":"<<catalog.str()<<"}\n";
    } else {
        for(std::size_t i=0;i<manifests.size();++i) {
            write_file(destination/("source-"+std::to_string(i)+"-reflink-folio.analysis.json"),manifests[i]);
            write_file(destination/("source-"+std::to_string(i)+"-reflink-folio.json"),runtime_manifests[i]);
        }
        write_file(destination/"reflink-folio-catalog.json",catalog.str());
        std::cout<<"catalog: "<<(fs::absolute(destination)/"reflink-folio-catalog.json")<<'\n';
    }
    return 0;
} catch(const std::exception& e) { std::cerr<<"error: "<<e.what()<<'\n'; return 1; }
