#pragma once
#include <Arduino.h>
#include <Preferences.h>
#include <memory>
#include <cmath>
#include "bed_fall.h"
#include "empty_power_fall.h"
#include "sensor_profile.h"

#ifndef HRS_SITE_FRONT
#define HRS_SITE_FRONT (-.8)
#define HRS_SITE_BACK .8
#endif

// Dedicated to the 2.9 m ceiling installation. Every persisted profile includes
// its geometry, radar configuration and the request that produced it.
class ServerEmpty {
    const HrsBedConfig site{0,0,2.9,0,-90,0,-.5,.5,HRS_SITE_FRONT,HRS_SITE_BACK,.8,.3};
    struct Header {
        HrsBedConfig geometry;
        char profile[65];
        char request[33];
        double emptyMotion[34];
    };
    Preferences nvs;
    enum State { NoBaseline, Training, Ready, Fault } state = NoBaseline;
    bool storageOpen=false;
    char request[33]{};
    double ceiling[34]{}, excess[34]{}, sumSquares[34]{};
    int32_t sums[34][24]{};
    unsigned block=0;
    uint32_t lastFrame=0;
    bool haveFrame=false;
    HrsEmptyPower floor{};
    struct RateSample {uint32_t frame; int16_t hr,rr;};
    RateSample minute[60]{};
    unsigned rows=0, next=0;
    bool occupied=false, haveRate=false;
    uint32_t since=0, second=0, seq=0, rateFrame=0;
    int hr=-1, rr=-1;

    void resetMotion(){
        block=0;
        memset(sums,0,sizeof(sums));
        memset(sumSquares,0,sizeof(sumSquares));
    }
    void motion(const int16_t *iq,bool learning){
        for(unsigned b=0;b<34;++b){
            const int16_t *v=iq+(b+4)*24;
            for(unsigned j=0;j<24;++j){
                sums[b][j]+=v[j];
                sumSquares[b]+=double(v[j])*v[j];
            }
        }
        if(++block!=20) return;
        for(unsigned b=0;b<34;++b){
            double variance=sumSquares[b];
            for(auto sum:sums[b]) variance-=double(sum)*sum/20.;
            double db=10.*log10(1.+std::max(0.,variance)/240.);
            if(learning) ceiling[b]=std::max(ceiling[b],db);
            else excess[b]=db-ceiling[b];
        }
        resetMotion();
    }

    void resetMinute(){occupied=haveRate=false;rows=next=0;hr=rr=-1;}
    void average(PMResult &p){
        if(p.presence!=1){
            resetMinute();p.heart10=p.breath10=-1;return;
        }
        if(!occupied){since=p.frame;second=UINT32_MAX;occupied=true;}
        if(p.vital_seq && (!haveRate || seq!=p.vital_seq)){
            haveRate=true;seq=p.vital_seq;rateFrame=p.frame;
        }
        const uint32_t age=p.frame-since;
        if(second!=age/10){
            second=age/10;
            const bool fresh=haveRate && p.frame-rateFrame<10;
            minute[next]={p.frame,int16_t(fresh?p.heart10:-1),int16_t(fresh?p.breath10:-1)};
            next=(next+1)%60;rows=std::min(60u,rows+1);
            int sum[2]{},n[2]{};bool recent[2]{};
            for(unsigned i=0;i<rows;++i){
                const auto &s=minute[i];const uint32_t elapsed=p.frame-s.frame;
                if(elapsed>=600) continue;
                const int rate[]={s.hr,s.rr};
                for(unsigned k=0;k<2;++k) if(rate[k]>0){
                    sum[k]+=rate[k];++n[k];recent[k]|=elapsed<=20;
                }
            }
            hr=age>=600 && recent[0]?(sum[0]+n[0]/2)/n[0]:-1;
            rr=age>=600 && recent[1]?(sum[1]+n[1]/2)/n[1]:-1;
        }
        p.heart10=hr;p.breath10=rr;
    }
    static bool valid(const char *id) {
        return strlen(id)==32 && strspn(id,"0123456789abcdef")==32;
    }

    // NVS stores the complete reference and request in one checksummed blob.
    // Never invalidate the previous blob while another reference is learning.
    bool transfer(bool writing) {
        const size_t size=hrs_bed_profile_size(), bytes=sizeof(Header)+size;
        if(!size || bytes>8192) return false;
        if(!writing && nvs.getBytesLength("reference")!=bytes) return false;
        std::unique_ptr<uint8_t[]> data(new(std::nothrow) uint8_t[bytes]);
        if(!data) return false;
        Header h{};
        if(writing){
            h.geometry=site;
            strcpy(h.profile,SENSOR_PROFILE_SHA256);
            strcpy(h.request,request);
            memcpy(h.emptyMotion,ceiling,sizeof(ceiling));
            memcpy(data.get(),&h,sizeof(h));
            return hrs_bed_write_profile(data.get()+sizeof(h),size)
                && nvs.putBytes("reference",data.get(),bytes)==bytes;
        }
        if(nvs.getBytes("reference",data.get(),bytes)!=bytes) return false;
        memcpy(&h,data.get(),sizeof(h));
        if(memcmp(&h.geometry,&site,sizeof(site)) || memcmp(h.profile,SENSOR_PROFILE_SHA256,65)
           || h.request[32] || !valid(h.request)
           || !hrs_bed_read_profile(data.get()+sizeof(h),size)) return false;
        strcpy(request,h.request);
        memcpy(ceiling,h.emptyMotion,sizeof(ceiling));
        return true;
    }
public:
    PMConfig vitalGeometry() const {
        return {float(site.z),float(site.pitch),float(site.yaw),float(site.left),float(site.right),
                float(site.front),float(site.back),float(site.height),float(site.margin),1};
    }
    void begin(){
        storageOpen=nvs.begin("hrs-empty-v1",false);
        if(!storageOpen || !hrs_bed_configure(&site)){state=Fault;return;}
        if(nvs.isKey("reference")) state=transfer(false)?Ready:Fault;
    }
    bool ready() const {return state==Ready;}
    void breakStream(){
        hrs_bed_break_stream();hrs_power_reset(&floor);resetMinute();resetMotion();
        memset(excess,0,sizeof(excess));haveFrame=false;
        if(state==Training) memset(ceiling,0,sizeof(ceiling));
    }
    bool start(const char *id){
        if(!storageOpen || !valid(id)) return false;
        if(state==Training || state==Ready){
            if(!strcmp(request,id)) return true;
            if(state==Training) return false;
        }
        if(!hrs_bed_configure(&site)){state=Fault;return false;}
        strcpy(request,id);
        state=Training;
        breakStream();
        pm_reset();
        return true;
    }
    PMResult measure(uint32_t frame,const int16_t *iq,const PMPoint *points,size_t count){
        PMResult p{};p.frame=frame;p.heart10=p.breath10=p.presence=p.fall=-1;
        if(state!=Training && state!=Ready) return p;
        if(haveFrame && frame-lastFrame!=1){breakStream();pm_reset();}
        lastFrame=frame;haveFrame=true;
        auto result=hrs_bed_step(frame,iq,points,count);
        if(result.phase==HRS_BED_RESOURCE_ERROR){state=Fault;return p;}
        if(state==Training){
            if(result.phase==HRS_BED_WAITING){resetMotion();memset(ceiling,0,sizeof(ceiling));}
            else motion(iq,true);
            if(result.phase==HRS_BED_READY) state=transfer(true)?Ready:Fault;
            return p;
        }
        motion(iq,false);
        p=pm_step(frame,iq,12,points,count,.09384014489f);
        HrsPowerEvent event{};
        const bool vacant=p.presence==0 && !hrs_bed_standing(points,count,excess);
        p.fall=hrs_power_update(&floor,frame,hrs_bed_new_floor_db(),vacant,0,&event);
        average(p);
        return p;
    }
    void status(char *out,size_t bytes) const {
        const char *names[]={"WAIT_COMMAND","TRAINING","READY","ERROR"};
        snprintf(out,bytes,"SERVER_EMPTY_1 state=%s request=%s phase=%d",names[state],
                 request[0]?request:"-",hrs_bed_phase());
    }
};
