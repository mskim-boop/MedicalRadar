#pragma once
#include <cstring>
#include <vector>

// The preview stores one "reference" blob. Preserve it across simulated boots.
class Preferences {
    static std::vector<unsigned char> &blob() {
        static std::vector<unsigned char> bytes;
        return bytes;
    }
public:
    bool begin(const char*, bool) { return true; }
    bool isKey(const char*) const { return !blob().empty(); }
    size_t getBytesLength(const char*) const { return blob().size(); }
    size_t putBytes(const char*, const void *data, size_t size) {
        auto bytes = static_cast<const unsigned char*>(data);
        blob().assign(bytes, bytes + size);
        return size;
    }
    size_t getBytes(const char*, void *out, size_t size) const {
        if (blob().size() != size) return 0;
        std::memcpy(out, blob().data(), size);
        return size;
    }
};
