#include "hybrid.h"
#include "boot_reflection.h"
#include "empty_power_fall.h"
#include "scene_window.h"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <memory>
#include <new>

namespace {
constexpr unsigned antennas=12, planes=5, max_rows=34, max_directions=676;
const HybridSite *site=nullptr;
std::unique_ptr<float[]> integrated;
BootReflection learner;
float *boot_limits=nullptr;
int boot_phase=HRS_BED_UNCONFIGURED;
unsigned progress=0,resource_stage=0;
HrsEmptyPower flutter{};
Scene occupancy{};
unsigned filled=0;
uint32_t previous=0;
bool seen=false, alarm_latched=false;
double raw=NAN, excess=NAN;
double regional[4];

// Integrate each incoming frame immediately, keeping the five-frame sum order.
// This leaves time to drain the 921600-baud radar UART on every frame.
void __attribute__((optimize("O3"))) integrate_floor(const int16_t *iq,bool fresh) {
    // The fixed steering table exceeds the ESP32 flash cache. Read each direction
    // once and use it across all ranges; convert each antenna sample only once.
    static float inputs[max_rows][antennas*2];
    const unsigned rows=site->rows,dirs=site->directions;
    for(unsigned r=0;r<rows;++r){
        const int16_t *in=iq+site->range_bins[r]*antennas*2;
        for(unsigned k=0;k<antennas*2;++k) inputs[r][k]=float(in[k]);
    }
    for(unsigned d=0;d<dirs;++d) {
        float coeff[antennas*2];
        std::memcpy(coeff,site->steering+d*antennas*2,sizeof(coeff));
        float *out=integrated.get()+d*rows;
        for(unsigned r=0;r<rows;++r) {
            const float *row=inputs[r];
            float re=0,im=0;
            #pragma GCC unroll 12
            for(unsigned a=0;a<antennas;++a) {
                const float i=row[a*2+1],q=row[a*2];
                re+=i*coeff[a*2]-q*coeff[a*2+1];
                im+=i*coeff[a*2+1]+q*coeff[a*2];
            }
            const float value=re*re+im*im;
            out[r]=filled==0?value:out[r]+value;
        }
    }
    if(!fresh) return;
    double sums[4]={};
    bool sides[2]={};
    raw=excess=0;
    for(unsigned r=0;r<rows;++r) {
        const float *limits=site->signed_limits+r*dirs;
        double peak=-INFINITY;
        for(unsigned d=0;d<dirs;++d) {
            float &value=integrated[d*rows+r];
            value/=planes;
            peak=std::max(peak,double(value)-std::fabs(limits[d]));
        }
        const double gate=std::max(1.,.25*peak);
        for(unsigned d=0;d<dirs;++d) if(std::signbit(limits[d])) {
            unsigned bit=r*dirs+d;
            int side=(site->left_bits[bit/8] & (1u<<(bit%8))) ? 0 : 2;
            double value=integrated[d*rows+r];
            sides[side/2]=true;sums[side]+=value;
            raw+=value;
            double diff=value-std::fabs(limits[d]);
            if(diff>gate){excess+=diff;sums[side+1]+=diff;}
        }
    }
    for(int i=0;i<4;++i) regional[i]=sides[i/2]?10*std::log10(1+sums[i]):NAN;
}
}

void hybrid_break() {
    if(boot_phase==HRS_BED_WAITING || boot_phase==HRS_BED_LEARNING) {
        if(hrs_bed_phase()!=HRS_BED_READY) {
            learner.release();boot_phase=HRS_BED_WAITING;progress=0;
        }
    }
    seen=false; filled=0; raw=excess=NAN;
    hrs_bed_break_stream();
    hrs_below_reset();
    std::fill(regional,regional+4,NAN);
    hrs_scene_reset(&occupancy);
    hrs_power_reset(&flutter);
}
void hybrid_ack() { alarm_latched=false; }
static int initialize(const HybridSite *s,float *fresh_limits) {
    learner.release(); boot_limits=fresh_limits;boot_phase=HRS_BED_UNCONFIGURED;progress=0;resource_stage=0;
    site=nullptr; integrated.reset(); alarm_latched=false;
    hybrid_break();
    if(!s || !s->rows || s->rows>max_rows || !s->directions || s->directions>max_directions
       || !s->left_bits || !s->range_bins || !s->signed_limits || !s->steering || !s->point_profile) return 0;
    for(unsigned r=0;r<s->rows;++r)
        if(s->range_bins[r]>=128 || (r && s->range_bins[r]<=s->range_bins[r-1])) return 0;
    if(!hrs_bed_configure(&s->geometry)) return 0;
    if(fresh_limits) {
        for(unsigned r=0;r<s->rows;++r) if(s->range_bins[r]<4 || s->range_bins[r]>37) return 0;
        site=s;boot_phase=HRS_BED_WAITING;return 1;
    }
    if(!hrs_bed_read_profile(s->point_profile,s->point_bytes)) return 0;
    integrated.reset(new(std::nothrow) float[s->rows*s->directions]);
    if(!integrated) return 0;
    site=s;
    return 1;
}
int hybrid_begin(const HybridSite *s){return initialize(s,nullptr);}
int hybrid_boot(const HybridSite *s,float *limits){return limits && initialize(s,limits);}
int hybrid_boot_phase(){return boot_phase;}
unsigned hybrid_progress(){return progress;}
unsigned hybrid_error(){return resource_stage;}
HybridResult hybrid_step(uint32_t n,const int16_t *iq,const PMPoint *points,size_t count) {
    HybridResult out{-1,alarm_latched?1:-1,0,0,0};
    if(!site || !iq || count>512 || (count && !points)){hybrid_break();return out;}
    if(boot_phase==HRS_BED_RESOURCE_ERROR) return out;
    if(seen && n-previous!=1 && boot_limits && boot_phase!=HRS_BED_READY) hybrid_break();
    if(seen && n-previous!=1) { filled=0; raw=excess=NAN; std::fill(regional,regional+4,NAN); }
    previous=n; seen=true;
    const auto point=hrs_bed_step(n,iq,points,count);
    if(boot_limits && boot_phase!=HRS_BED_READY) {
        if(point.phase==HRS_BED_RESOURCE_ERROR) {learner.release();resource_stage=1;boot_phase=point.phase;return out;}
        if(point.phase==HRS_BED_WAITING) {
            if(boot_phase==HRS_BED_LEARNING || progress>=100) {learner.release();progress=0;}
            else ++progress;
            boot_phase=HRS_BED_WAITING;return out;
        }
        boot_phase=HRS_BED_LEARNING;
        if(!learner.start(site->directions)) {resource_stage=10+learner.allocation_stage;boot_phase=HRS_BED_RESOURCE_ERROR;return out;}
        progress=std::min(400u,progress+1);
        if(learner.add(iq,site->steering)) {
            learner.finish(*site,boot_limits);
            integrated.reset(new(std::nothrow) float[site->rows*site->directions]);
            if(!integrated) resource_stage=2;
            boot_phase=integrated?HRS_BED_READY:HRS_BED_RESOURCE_ERROR;
            hybrid_break();
        }
        return out;
    }
    if(point.phase!=HRS_BED_READY){hybrid_break();return out;}
    const bool fresh=filled+1==planes;
    integrate_floor(iq,fresh);
    filled=fresh?0:filled+1;
    const double h=hrs_bed_local_height();
    const double upper=std::max(.24,(site->geometry.height ? site->geometry.height : .30)+.04);
    out.presence=hrs_scene_step(&occupancy,n,h,raw,excess,upper);

    HrsPowerEvent event{};
    out.event=point.evidence;
    out.motion_frame=point.motion_frame; out.hold_frames=point.hold_frames;
    const int below=hrs_below_step(n,regional,(site->geometry.left+site->geometry.right)/2,out.event,&out.motion_frame,&out.hold_frames);
    if(below==2) out.event=7;
    const bool enabled=out.presence==0 && !point.pending && below!=1 && (!std::isfinite(h)||h<upper);
    if(hrs_power_update(&flutter,n,fresh?10*std::log10(1+excess):NAN,enabled,out.event!=0,&event)) {
        out.event=6;out.motion_frame=event.start_frame;out.hold_frames=event.hold_frames;
    }
    if(out.event) alarm_latched=true;
    out.alarm=alarm_latched;
    return out;
}
