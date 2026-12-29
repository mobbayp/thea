// Indexed byte-pair training and encoding. Use Clang C++20 -O3.
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <optional>
#include <string_view>
#include <vector>

static inline uint64_t splitmix64(uint64_t x) {
    x += 0x9e3779b97f4a7c15ULL;
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}

static inline uint64_t fnv_mix(uint64_t h, uint64_t v) {
    return (h ^ v) * 1099511628211ULL;
}

static std::string_view corpus_template(int64_t idx) {
    switch (idx) {
        case 0: return "The compiler lowers unboxed layout structs directly into LLVM registers without heap allocation.";
        case 1: return "fn parse_request(buf: ByteSlice) -> Status { match method { GET => 1, POST => 2, _ => 0 } }";
        case 2: return "2026-12-26T09:30:00Z INFO http.worker request_id=48291 latency_us=142 status=200 path=/api/v2/tokens";
        case 3: return "In-place mutation updates self.counts[slot] += 1 and keeps L1 cache lines hot during BPE training.";
        case 4: return "for (key, value) in entries { tree.insert(key, value); checksum = fnv_mix(checksum, value); }";
        case 5: return "WARNING: memory pressure detected on shard_04; compacting open-addressed hash table generation.";
        case 6: return "Vector integration computes diff = pj - pi; inv = 1.0 / sqrt(diff.norm2() + eps2); acc += diff * inv.";
        case 7: return "Zero-allocation HTTP/1.1 parsing scans request lines, headers, content-length, and chunked flags.";
        case 8: return "trait IndexMut { index_set(mut self, i: Int, v: Int) } // ergonomic operator overloading in Thea v2";
        case 9: return "ERROR [TH203] cannot mutate immutable binding; fix_hint: declare variable with `mut` keyword.";
        case 10: return "Raytracing evaluates primary rays, shadow occlusion tests, specular highlights, and four reflections.";
        case 11: return "defer arena.destroy() guarantees LIFO cleanup across normal exits, early returns, break, and continue.";
        case 12: return "SELECT token_id, frequency FROM bpe_merges WHERE frequency >= 2 ORDER BY frequency DESC, pair ASC;";
        case 13: return "OrcV2 LLJIT overlaps LLVM-C.dll loading with compiler IR pipe emission for sub-40ms cold execution.";
        case 14: return "if let Some(best) = freq_map.find_best() { rules.push(best); tokens.apply_merge(best.l, best.r); }";
        default: return "Systems benchmarks verify 100% bit-exact 64-bit FNV-1a parity between Thea LLVM 23 and Clang 23 C++20.";
    }
}

struct TokenBuf {
    std::vector<uint16_t> data;
    int64_t length = 0;
};

struct PairIndex {
    int64_t width;
    std::vector<uint32_t> counts;
    std::vector<uint32_t> active;

    PairIndex(int64_t n, int64_t w) : width(w) {
        if (n < 0 || n > UINT32_MAX || w < 256 || w > 65535)
            std::abort();
        counts.resize(w * w);
        // Each round compacts stale edges. Every newly introduced edge
        // touches the fresh token ID, so at most two rows of keys are added.
        active.resize(std::min({n * 3, w * w, n + 2 * w}));
    }

    // Zero denotes an unseen pair. Other entries hold frequency + 1.
    int64_t add(int64_t key, int64_t used) {
        auto &count = counts[key];
        if (count == 0) {
            active[used++] = key;
            count = 2;
        } else {
            ++count;
        }
        return used;
    }

    void drop(int64_t key) { --counts[key]; }

    struct Winner {
        int64_t key, freq, used;
    };

    Winner best(int64_t used) {
        int64_t kept = 0;
        uint64_t rank = 0;
        for (int64_t k = 0; k < used; ++k) {
            uint32_t candidate = active[k];
            uint32_t count = counts[candidate];
            active[kept] = candidate;
            kept += count > 1;
            uint64_t score = (uint64_t(count) << 32) | uint64_t(~candidate);
            rank = score > rank ? score : rank;
        }
        if (kept == 0)
            return {-1, 0, 0};
        return {int64_t(uint32_t(~rank)), int64_t(rank >> 32) - 1, kept};
    }
};

struct Occurrences {
    std::vector<uint32_t> before, after, original, introduced, starts, ends;
    std::vector<uint16_t> neighbors;
    Occurrences(int64_t n, int64_t width)
        : before(n), after(n), original(n), introduced(n), starts(width + 1), ends(width), neighbors(n) {}
    void reset(const std::vector<uint16_t> &data, int64_t n) {
        std::fill_n(ends.begin(), 256, 0U);
        for (int64_t p = 0; p < n; p++) {
            before[p] = p ? p - 1 : 0;
            after[p] = p + 1;
        }
        for (int64_t i = 0; i < n; ++i)
            ++ends[data[i]];
        uint32_t offset = 0;
        for (int b = 0; b < 256; ++b) {
            offset += ends[b];
            ends[b] = starts[b] = offset;
        }
        starts[256] = 0;
        uint16_t next = UINT16_MAX;
        for (int64_t i = n - 1; i >= 0; --i) {
            original[--starts[data[i]]] = i;
            neighbors[i] = next;
            next = data[i];
        }
    }
    int64_t apply(std::vector<uint16_t> &data, int64_t n, PairIndex &pairs, int64_t used, int64_t left,
                  int64_t right, int64_t id, bool train) {
        auto &order = left < 256 ? original : introduced;
        uint32_t keep = starts[left], append = starts[id];
        int64_t width = pairs.width;
        int64_t stop = ends[left];
        for (int64_t read = keep; read < stop; read++) {
            int64_t i = order[read];
            uint16_t successor = neighbors[i];
            order[keep] = i;
            if (successor == right) {
                int64_t j = after[i], q = after[j];
                if (i > 0) {
                    int64_t p = before[i];
                    neighbors[p] = id;
                    if (train) {
                        int64_t row = data[p] * width;
                        pairs.drop(row + left);
                        used = pairs.add(row + id, used);
                    }
                }
                if (train && q < n) {
                    int64_t col = neighbors[j];
                    pairs.drop(right * width + col);
                    used = pairs.add(id * width + col, used);
                }
                neighbors[i] = neighbors[j];
                neighbors[j] = UINT16_MAX;
                data[i] = static_cast<uint16_t>(id);
                data[j] = UINT16_MAX;
                after[i] = q;
                if (q < n)
                    before[q] = i;
                introduced[append++] = i;
            } else {
                keep += successor != UINT16_MAX;
            }
        }
        ends[left] = keep;
        ends[id] = append;
        starts[id + 1] = append;
        return used;
    }

    int64_t finish(std::vector<uint16_t> &data, int64_t n) {
        int64_t w = 0;
        for (int64_t i = 0; i < n; ++i) {
            auto t = data[i];
            data[w] = t;
            w += t != UINT16_MAX;
        }
        return w;
    }
};

static TokenBuf build_corpus_tokens(int64_t num_lines, uint64_t seed) {
    int64_t max_bytes = num_lines * 136;
    uint8_t* staging = static_cast<uint8_t*>(std::calloc(static_cast<size_t>(max_bytes), 1));
    uint64_t s = seed;
    int64_t pos = 0;
    for (int64_t line = 0; line < num_lines; ++line) {
        s = splitmix64(s);
        auto tmpl = corpus_template(static_cast<int64_t>(s & 15ULL));
        if (tmpl.size() > 130) std::abort();
        for (size_t j = 0; j < tmpl.size(); ++j) {
            staging[pos++] = static_cast<uint8_t>(tmpl[j]);
        }
        int64_t tag_num = static_cast<int64_t>((s >> 8) & 63ULL);
        staging[pos++] = 32;
        staging[pos++] = 91;
        staging[pos++] = static_cast<uint8_t>(48 + (tag_num / 10));
        staging[pos++] = static_cast<uint8_t>(48 + (tag_num % 10));
        staging[pos++] = 93;
        staging[pos++] = 10;
    }
    TokenBuf buf;
    buf.data.resize(static_cast<size_t>(pos));
    buf.length = pos;
    for (int64_t i = 0; i < pos; ++i) buf.data[i] = staging[i];
    std::free(staging);
    return buf;
}

struct BpeResult {
    uint64_t checksum;
    int64_t train_orig_len, train_final_len, test_orig_len, test_final_len, merges_learned;
};

static BpeResult run_bpe_benchmark(int64_t num_merges) {
    auto train_buf = build_corpus_tokens(512, 0x123456789ABCDEF0ULL);
    auto test_buf = build_corpus_tokens(256, 0x13579BDF2468ACE0ULL);
    int64_t train_orig = train_buf.length;
    int64_t test_orig = test_buf.length;

    int64_t width = 256 + num_merges;
    PairIndex pairs(train_orig, width);
    if (test_orig > UINT32_MAX) std::abort();
    Occurrences positions(std::max(train_orig, test_orig), width);
    positions.reset(train_buf.data, train_orig);
    int64_t used = 0;
    for (int64_t i = 0; i + 1 < train_orig; ++i)
        used = pairs.add(train_buf.data[i] * width + train_buf.data[i+1], used);
    std::vector<int64_t> keys(num_merges), frequencies(num_merges);
    int64_t m = 0;
    for (; m < num_merges; ++m) {
        auto best = pairs.best(used);
        if (best.key < 0) break;
        int64_t l = best.key / width, r = best.key % width, id = 256 + m;
        used = positions.apply(train_buf.data, train_orig, pairs, best.used, l, r, id, true);
        pairs.counts[best.key] = 1;
        keys[m] = best.key;
        frequencies[m] = best.freq;
    }
    train_buf.length = positions.finish(train_buf.data, train_orig);
    positions.reset(test_buf.data, test_orig);
    for (int64_t k = 0; k < m; ++k)
        positions.apply(test_buf.data, test_orig, pairs, 0, keys[k] / width, keys[k] % width, 256 + k, false);
    test_buf.length = positions.finish(test_buf.data, test_orig);

    uint64_t h = 1469598103934665603ULL;
    for (int64_t k = 0; k < m; ++k) {
        h = fnv_mix(h, keys[k] / width);
        h = fnv_mix(h, keys[k] % width);
        h = fnv_mix(h, 256 + k);
        h = fnv_mix(h, frequencies[k]);
    }
    h = fnv_mix(h, static_cast<uint64_t>(train_buf.length));
    for (int64_t i = 0; i < train_buf.length; ++i) h = fnv_mix(h, static_cast<uint64_t>(train_buf.data[i]));
    h = fnv_mix(h, static_cast<uint64_t>(test_buf.length));
    for (int64_t i = 0; i < test_buf.length; ++i) h = fnv_mix(h, static_cast<uint64_t>(test_buf.data[i]));

    return BpeResult{h, train_orig, train_buf.length, test_orig, test_buf.length, m};
}

int main(int argc, char** argv) {
    int trials = 1;
    if (argc > 1) {
        int v = std::atoi(argv[1]);
        if (v > 0) trials = v;
    }
    int warmup = trials > 1 ? 1 : 0;
    BpeResult ref{};
    for (int w = 0; w < warmup; ++w) ref = run_bpe_benchmark(128);

    std::vector<int64_t> times(static_cast<size_t>(trials));
    for (int t = 0; t < trials; ++t) {
        auto t0 = std::chrono::steady_clock::now();
        auto res = run_bpe_benchmark(128);
        auto t1 = std::chrono::steady_clock::now();
        times[t] = std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count();
        if (t == 0 && warmup == 0) ref = res;
        else if (res.checksum != ref.checksum) {
            std::fprintf(stderr, "non-deterministic BPE checksum\n");
            return 2;
        }
    }
    std::sort(times.begin(), times.end());
    int64_t med_ns = times[trials / 2];
    std::printf("bench=bpe_tokenizer checksum=%lld:%lld u64=%lld->%lld test=%lld->%lld merges=%lld\n",
                (long long)(ref.checksum >> 32), (long long)(ref.checksum & 0xFFFFFFFFULL),
                (long long)ref.train_orig_len, (long long)ref.train_final_len,
                (long long)ref.test_orig_len, (long long)ref.test_final_len,
                (long long)ref.merges_learned);
    std::printf("%llu\n", (unsigned long long)ref.checksum);
    std::printf("kernel_ns=%lld\n", (long long)med_ns);
    return 0;
}
