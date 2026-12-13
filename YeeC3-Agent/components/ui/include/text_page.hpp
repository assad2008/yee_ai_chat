#pragma once
#include <array>
#include <cstdint>
#include <string_view>

namespace yee {
// UTF-8 input. Unsupported non-BMP characters occupy one fallback cell.
inline uint16_t next_glyph(std::string_view& text) {
    if (text.empty()) return '?';
    const auto c=uint8_t(text.front());
    text.remove_prefix(1);
    if (c<128) return c<32 ? ' ' : c;
    if (c<0xc2 || c>=0xf5) return '?';
    int n=c<0xe0 ? 1 : c<0xf0 ? 2 : 3;
    unsigned cp=c & (0x7f >> (n+1));
    for (int i=0;i<n;++i) {
        if (text.empty() || (text.front()&0xc0)!=0x80) return '?';
        cp=(cp<<6)|(text.front()&63);
        text.remove_prefix(1);
    }
    if (n==3 || (n==2 && cp<2048) || (cp>=0xd800 && cp<=0xdfff)) return '?';
    return uint16_t(cp);
}
struct Page {
    std::array<uint16_t,48> cells{};
    std::array<uint8_t,3> lengths{},widths{};
    size_t count=0;
    size_t pages=0;
};
inline Page page_of(std::string_view text,size_t page) {
    Page result;
    size_t lines=0;
    while (!text.empty()) {
        while (!text.empty() && uint8_t(text.front())<=32) text.remove_prefix(1);
        if (text.empty()) break;
        std::array<uint16_t,16> row{};
        unsigned width=0,count=0;
        while (!text.empty() && width<16) {
            if (text.front()=='\n') break;
            auto rest=text;
            auto cp=next_glyph(rest);
            unsigned w=cp<128?1:2;
            if (width+w>16) break;
            // Move a short Latin word to the next row. Long words can wrap.
            if (width && cp>32 && cp<128 && (row[count-1]==' ' || row[count-1]>=128)) {
                size_t word=0;
                while (word<text.size() && word<=16 && uint8_t(text[word])>32 &&
                       uint8_t(text[word])<128) ++word;
                if (word<=16 && word+width>16 && cp!=',' && cp!='.' && cp!='!') break;
            }
            // Keep a closing mark with the preceding character.
            if (count && !rest.empty() && cp>32) {
                auto look=rest;
                uint16_t after=next_glyph(look);
                if (std::u16string_view(u"，。！？、；：”）》…,.!?").find(after)!=std::u16string_view::npos &&
                    width+w+(after<128?1:2)>16) break;
            }
            row[count++]=cp;
            width+=w;
            text=rest;
        }
        while (count && row[count-1]==' ') { --count; --width; }
        if (lines/3==page) {
            result.lengths[lines%3]=uint8_t(count);
            result.widths[lines%3]=uint8_t(width*8);
            for (unsigned i=0;i<count;++i) result.cells[result.count++]=row[i];
        }
        ++lines;
    }
    result.pages=(lines+2)/3;
    return result;
}
} // namespace yee
