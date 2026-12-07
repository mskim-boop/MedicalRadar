#pragma once
#include "hybrid.h"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <memory>
#include <new>
#include <cstdlib>
#ifdef ESP32
#include <esp_heap_caps.h>
#endif

// 60 maps of five consecutive samples. Keep only the three largest values
// per cell: NumPy's linear 98th percentile lies between ranks 57 and 58.
class BootReflection {
    static constexpr unsigned first=4, ranges=34, channels=24, block=5, tile=8;
    struct Peaks {
        uint16_t high, second, third;
        void add(uint16_t v) {
            if(v<=third) return;
            if(v>=high) {third=second; second=high; high=v;}
            else if(v>=second) {third=second; second=v;}
            else third=v;
        }
    };
    static_assert(sizeof(Peaks)==6,"unexpected peak storage size");
    // Rounded 6-bit exponent / 10-bit significand fraction for positive powers.
    static uint16_t encode(float v) {
        if(v<=0) return 0;
        uint32_t u; std::memcpy(&u,&v,4);
        int x=int((u+4096u)>>13)-(95<<10);
        return uint16_t(std::max(1,std::min(65535,x)));
    }
    static float decode(uint16_t n) {
        if(!n) return 0;
        uint32_t bits=(uint32_t(n)+(95u<<10))<<13;
        float v;std::memcpy(&v,&bits,4);return v;
    }
    // Quantize the interpolated upper once so an exact median of those codes
    // can be selected with two small histograms (no extra full-size map).
    static uint16_t upper(const Peaks &p) {
        return encode(.18f*decode(p.third)+.82f*decode(p.second));
    }
    using Block=float[block][ranges][channels];
    std::unique_ptr<Block[]> frames;
    // ESP32 has additional internal RAM accessible only by aligned 32-bit
    // integer loads/stores. Pack two adjacent range cells in each three words.
    struct FreeWords { void operator()(uint32_t *p) const {std::free(p);} };
    std::unique_ptr<uint32_t[],FreeWords> tiles[(676+tile-1)/tile];
    unsigned dirs=0, write=0, in_block=0, stripe=block, samples=0;
    bool allocated=false;
    volatile uint32_t *pair(unsigned d,unsigned r) {
        return tiles[d/tile].get()+((d%tile)*ranges+r)/2*3;
    }
    Peaks cell(unsigned d,unsigned r) {
        volatile uint32_t *p=pair(d,r);
        const unsigned shift=(r%2)*16;
        return {uint16_t(p[0]>>shift),uint16_t(p[1]>>shift),uint16_t(p[2]>>shift)};
    }
    void put(unsigned d,unsigned r,Peaks v) {
        volatile uint32_t *p=pair(d,r);
        const unsigned shift=(r%2)*16;
        const uint32_t keep=~(uint32_t(65535)<<shift);
        p[0]=(p[0]&keep)|(uint32_t(v.high)<<shift);
        p[1]=(p[1]&keep)|(uint32_t(v.second)<<shift);
        p[2]=(p[2]&keep)|(uint32_t(v.third)<<shift);
    }
    void __attribute__((optimize("O3"))) process(const float *steering) {
        const unsigned end=(stripe+1)*dirs/block;
        const auto &input=frames[1-write];
        for(unsigned d=stripe*dirs/block;d<end;++d) {
            float coeff[channels];std::memcpy(coeff,steering+d*channels,sizeof(coeff));
            for(unsigned r=0;r<ranges;++r) {
                float power=0;
                for(unsigned t=0;t<block;++t) {
                    const float *p=input[t][r];float re=0,im=0;
                    #pragma GCC unroll 12
                    for(unsigned a=0;a<12;++a) {
                        const float i=p[2*a+1],q=p[2*a];
                        re+=i*coeff[2*a]-q*coeff[2*a+1];
                        im+=i*coeff[2*a+1]+q*coeff[2*a];
                    }
                    power+=re*re+im*im;
                }
                const uint16_t value=encode(power/block);
                Peaks peaks=cell(d,r);
                if(value>peaks.third) {peaks.add(value);put(d,r,peaks);}
            }
        }
        ++stripe;
    }
    unsigned select_bucket(const unsigned *hist,unsigned &rank) {
        for(unsigned i=0;i<255;++i) {if(rank<hist[i]) return i;rank-=hist[i];}
        return 255;
    }
public:
    unsigned allocation_stage=0;
    void release() {
        frames.reset(); for(auto &p:tiles) p.reset();
        allocated=false;write=in_block=samples=0;stripe=block;
    }
    bool start(unsigned directions) {
        if(allocated) return true;
        allocation_stage=1;dirs=directions;frames.reset(new(std::nothrow) Block[2]);
        if(!frames) return false;
        for(unsigned d=0;d<dirs;d+=tile) {
            const size_t words=std::min(8u,dirs-d)*ranges/2*3;
            allocation_stage=2+d/tile;
            uint32_t *p=nullptr;
#ifdef ESP32
            p=static_cast<uint32_t *>(heap_caps_malloc(words*4,MALLOC_CAP_32BIT|MALLOC_CAP_EXEC));
#endif
            if(!p) p=static_cast<uint32_t *>(std::malloc(words*4));
            tiles[d/tile].reset(p);
            if(!p) {release();return false;}
            volatile uint32_t *dst=p;
            for(size_t i=0;i<words;++i) dst[i]=0;
        }
        allocated=true;
        return true;
    }
    bool add(const int16_t *iq,const float *steering) {
        if(samples<300) {
            for(unsigned r=0;r<ranges;++r) {
                const int16_t *p=iq+(first+r)*channels;
                for(unsigned a=0;a<channels;++a) frames[write][in_block][r][a]=float(p[a]);
            }
            ++samples;
            if(++in_block==block) {write=1-write;in_block=0;stripe=0;}
        }
        if(stripe<block) process(steering);
        return samples==300 && stripe==block;
    }
    void finish(const HybridSite &s,float *limits) {
        unsigned high[256]={},low[2][256]={};
        for(unsigned d=0;d<dirs;++d) for(unsigned r=0;r<ranges;++r) {
            Peaks p=cell(d,r);p.high=upper(p);put(d,r,p);++high[p.high>>8];
        }
        unsigned k[2]={(dirs*ranges-1)/2,dirs*ranges/2};
        unsigned h[2]={select_bucket(high,k[0]),select_bucket(high,k[1])};
        for(unsigned d=0;d<dirs;++d) for(unsigned r=0;r<ranges;++r) {
            unsigned v=cell(d,r).high;
            for(unsigned i=0;i<2;++i) if((v>>8)==h[i]) ++low[i][v&255];
        }
        float median=0;
        for(unsigned i=0;i<2;++i) median+=.5f*decode((h[i]<<8)|select_bucket(low[i],k[i]));
        for(unsigned r=0;r<s.rows;++r) for(unsigned d=0;d<dirs;++d) {
            const unsigned i=r*dirs+d;
            limits[i]=std::copysign(4*std::max(median,decode(cell(d,s.range_bins[r]-first).high)),limits[i]);
        }
        release();
    }
};
