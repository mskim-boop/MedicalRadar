#pragma once

#include <Arduino.h>
#include <SPIFFS.h>
#include <Preferences.h>
#include <esp_partition.h>
#include <memory>
#include <algorithm>
#include <esp_timer.h>
#include "hybrid.h"
#include "hybrid_steering.h"

class HybridStorage {
    Preferences prefs;
    File upload;
    std::unique_ptr<uint8_t[]> image;
    HybridSite site{};
    size_t imageSize=0;
    uint32_t referenceCrc=0, learnedFrame=0;
    int64_t learnedUs=0;
    char calibrationId[33]={};
    bool mounted=false;
    bool prefsReady=false;
    int active=-1;
    uint32_t length=0, expectedCrc=0, written=0;
    static const char *name(int slot){return slot ? "/hrs-bed-b.bin" : "/hrs-bed-a.bin";}
    static uint32_t word(const uint8_t *p){uint32_t u;memcpy(&u,p,4);return u;}

    bool mount(bool installing) {
        if(mounted) return true;
        mounted=SPIFFS.begin(false);
        if(mounted || !installing) return mounted;
        const auto *part=esp_partition_find_first(ESP_PARTITION_TYPE_DATA,ESP_PARTITION_SUBTYPE_DATA_SPIFFS,"spiffs");
        if(!part) return false;
        // Initialize only unused flash. Preserve any existing, unrecognized filesystem.
        uint8_t buffer[256];
        for(size_t offset=0;offset<part->size;offset+=sizeof(buffer)) {
            if(esp_partition_read(part,offset,buffer,sizeof(buffer))!=ESP_OK) return false;
            for(auto byte:buffer) if(byte!=0xff) return false;
        }
        mounted=SPIFFS.begin(true);
        return mounted;
    }

    bool load(int slot) {
        if(!mounted || slot<0 || slot>1) return false;
        File file=SPIFFS.open(name(slot),"r");
        if(!file || file.size()<124 || file.size()>112*1024) return false;
        size_t size=file.size();
        std::unique_ptr<uint8_t[]> bytes(new(std::nothrow) uint8_t[size]);
        if(!bytes || file.read(bytes.get(),size)!=size) return false;
        uint8_t *p=bytes.get();
        if(memcmp(p,"HBS2",4) || checksum(p,size-4)!=word(p+size-4)) return false;
        unsigned point=word(p+100),rows=word(p+104),dirs=word(p+108);
        if(point<4 || point>8192 || !rows || rows>34 || dirs!=HYBRID_DIRECTIONS) return false;
        size_t start=(112+point+rows+3)&~size_t(3);
        if(start+rows*dirs*4+(rows*dirs+7)/8+4!=size) return false;
        HybridSite candidate{};
        memcpy(&candidate.geometry,p+4,sizeof(HrsBedConfig));
        candidate.point_profile=p+112;candidate.point_bytes=point;
        candidate.range_bins=p+112+point;
        candidate.rows=rows;candidate.directions=dirs;
        candidate.signed_limits=reinterpret_cast<const float *>(p+start);
        candidate.left_bits=p+start+rows*dirs*4;
        candidate.steering=hybrid_steering;
        for(unsigned i=0;i<rows*dirs;++i)
            if(!isfinite(candidate.signed_limits[i])) return false;
        learnedUs=0;calibrationId[0]=0;
        site=candidate;
        if(!hybrid_boot(&site,reinterpret_cast<float *>(p+start))) {hybrid_begin(nullptr);return false;}
        imageSize=size;image=std::move(bytes);
        return true;
    }
public:
    void capture(uint32_t frame) {
        if(learnedUs || !ready || hybrid_boot_phase()!=HRS_BED_READY) return;
        const auto completed=esp_timer_get_time();
        uint8_t *p=image.get();
        if(!p || !hrs_bed_write_profile(p+112,site.point_bytes)) return;
        // The signed limit table in this buffer already contains this boot's learned powers.
        referenceCrc=checksum(p,imageSize-4);
        memcpy(p+imageSize-4,&referenceCrc,4);
        snprintf(calibrationId,sizeof(calibrationId),"%08x%08x%08x%08x",
                 esp_random(),esp_random(),esp_random(),esp_random());
        learnedUs=completed;learnedFrame=frame;
    }
    bool describe(char *buf,size_t cap) const {
        if(!ready || !learnedUs || hybrid_boot_phase()!=HRS_BED_READY) return false;
        snprintf(buf,cap,"HBR1 %s %012llx %lld %lld %lu %u %08lx",calibrationId,
                 (unsigned long long)ESP.getEfuseMac(),(long long)learnedUs,(long long)esp_timer_get_time(),
                 (unsigned long)learnedFrame,(unsigned)imageSize,(unsigned long)referenceCrc);
        return true;
    }
    size_t readReference(const char *id,uint32_t offset,uint8_t *dst,size_t cap) const {
        if(!ready || !learnedUs || hybrid_boot_phase()!=HRS_BED_READY ||
           strcmp(id,calibrationId) || offset>=imageSize) return 0;
        size_t n=std::min(cap,imageSize-offset);
        memcpy(dst,image.get()+offset,n);
        return n;
    }
    static uint32_t checksum(const uint8_t *p,size_t size) {
        uint32_t crc=0xffffffff;
        while(size--){crc^=*p++;for(int i=0;i<8;++i)crc=(crc>>1)^((crc&1)?0xedb88320:0);}
        return ~crc;
    }
    bool ready=false;
    void begin() {
        prefsReady=prefs.begin("hrs-hybrid",false);
        if(!prefsReady) return;
        active=prefs.getInt("slot",-1);
        ready=active>=0 && mount(false) && load(active);
    }
    bool start(uint32_t size,uint32_t crc) {
        upload.close();
        if(!prefsReady || size<124 || size>112*1024 || !mount(true)) return false;
        upload=SPIFFS.open(name(active==0?1:0),"w");
        length=size; expectedCrc=crc; written=0;
        return bool(upload);
    }
    bool chunk(unsigned long offset,const char *hex) {
        if(!upload || offset!=written) return false;
        size_t n=strlen(hex);
        if(!n || n%2 || n>192 || written+n/2>length) return false;
        uint8_t b[96];
        for(size_t i=0;i<n;i+=2) {
            if(!isxdigit(hex[i])||!isxdigit(hex[i+1])) return false;
            char pair[3]={hex[i],hex[i+1],0};b[i/2]=strtoul(pair,nullptr,16);
        }
        if(upload.write(b,n/2)!=n/2) return false;
        written+=n/2;
        return true;
    }
    bool finish() {
        if(!upload || written!=length) return false;
        upload.close();
        int next=active==0?1:0;
        File f=SPIFFS.open(name(next),"r");
        uint8_t tail[4];
        if(!f || f.size()!=length || !f.seek(length-4) || f.read(tail,4)!=4 || word(tail)!=expectedCrc) return false;
        f.close();
        hybrid_begin(nullptr);image.reset();ready=false;
        if(load(next) && prefs.putInt("slot",next)==sizeof(int)) {
            active=next;ready=true;return true;
        }
        hybrid_begin(nullptr);image.reset();
        ready=load(active);
        return false;
    }
};
