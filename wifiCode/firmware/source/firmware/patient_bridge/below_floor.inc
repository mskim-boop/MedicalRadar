/* GUI BelowFloorFall. Point coordinates are transformed and motion-masked by Detector. */
struct BelowRow {uint32_t frame;double z;std::array<double,4> power;};
struct BelowHigh {uint32_t frame;XY xy;double z;};
struct BelowCandidate {
    bool active=false, uncommon=false;
    uint32_t start=0;
    XY anchor{};
    int side=0,missing=0,raised=0;
    double old_z=nan_value;
    std::array<double,2> center{},width{};
    std::deque<BelowRow> samples;
};
struct BelowDetector {
    std::deque<BelowRow> history;
    std::deque<BelowHigh> above;
    BelowCandidate probe;
    bool have_last=false;
    uint32_t last=0;

    static bool elevated(const std::vector<Point> &upper,XY xy) {
        int count=0;
        for(const auto &p:upper) if(near(p,xy,.75) && ++count>=2) return true;
        return false;
    }
    void begin(uint32_t frame,const std::vector<Point> &upper,double middle) {
        if(above.size()<3) return;
        XY xy=above.back().xy;
        if(elevated(upper,xy)) return;
        std::vector<double> zs;
        for(auto &p:above) if(near(p.xy,xy,.75)) zs.push_back(p.z);
        if(zs.size()<3) return;
        std::vector<double> first(zs.begin(),zs.begin()+3),end(zs.end()-3,zs.end());
        if(median(end)-median(first)>.15) return;
        int side=xy.x<middle?0:2;
        std::vector<double> levels[2],low;
        for(auto &r:history) if(frame-r.frame>=12 && frame-r.frame<=55 && std::isfinite(r.power[side])) {
            for(int k=0;k<2;++k) levels[k].push_back(r.power[side+k]);
            if(std::isfinite(r.z)) low.push_back(r.z);
        }
        if(levels[0].size()<25) return;
        probe=BelowCandidate{};probe.active=true;probe.anchor=xy;probe.side=side;probe.start=frame;
        probe.uncommon=low.size()<=.2*levels[0].size();
        if(low.size()>=20) probe.old_z=median(low);
        for(int k=0;k<2;++k) {probe.center[k]=median(levels[k]);probe.width[k]=spread(levels[k]);}
    }
    bool observe(const BelowRow &row,const std::vector<Point> &upper,uint32_t &held) {
        unsigned age=row.frame-probe.start;
        bool high=elevated(upper,probe.anchor);
        probe.raised=high?probe.raised+1:0;
        if(age>=120 || probe.raised>=3){probe.active=false;return false;}
        bool valid=std::isfinite(row.z) && std::isfinite(row.power[probe.side]) && !high;
        if(!valid) ++probe.missing;
        if(probe.missing>2) probe.samples.clear();
        if(!valid){
            if(age>=40 && probe.samples.empty()) probe.active=false;
            return false;
        }
        probe.missing=0;
        probe.samples.push_back(row);
        if(probe.samples.size()<51) return false;
        if(probe.samples.size()>51) probe.samples.pop_front();
        held=row.frame-probe.samples.front().frame;
        if(held<50 || held>55) return false;
        bool z_varies=true,z_shift=true,p_varies=true,p_shift=true,strong=probe.uncommon;
        for(int h=0;h<2;++h){
            std::vector<double> z,p[2];
            for(int i=h?25:0;i<(h?51:25);++i){
                auto &r=probe.samples[i];z.push_back(r.z);
                for(int k=0;k<2;++k)p[k].push_back(r.power[probe.side+k]);
            }
            z_varies &= spread(z)>=.015;
            z_shift &= probe.old_z-median(z)>=.018;
            for(int k=0;k<2;++k){
                p_varies &= spread(p[k])>=std::max(k?.25:.08,2*probe.width[k]);
                const double shift=median(p[k])-probe.center[k];
                p_shift &= shift>=std::max(k?.75:.20,2*probe.width[k]);
                strong &= shift>=(k?3.:2.);
            }
        }
        return ((z_varies||z_shift)&&(p_varies||p_shift))||strong;
    }
    int step(uint32_t frame,const std::vector<Point> &upper,double height,const double *regional,
             double middle,int existing,uint32_t &motion,uint32_t &hold) {
        if(have_last){
            uint32_t delta=frame-last;
            if(!delta || delta>3) *this=BelowDetector{};
            else if(probe.active) probe.missing+=delta-1;
        }
        have_last=true;last=frame;
        while(!above.empty() && frame-above.front().frame>=12) above.pop_front();
        BelowRow row{frame,height,{}};
        if(!(row.z>=-1.5 && row.z<=-.55)) row.z=nan_value;
        std::copy(regional,regional+4,row.power.begin());
        bool event=false;
        if(existing){probe.active=false;above.clear();}
        else {
            if(!probe.active) begin(frame,upper,middle);
            uint32_t duration=0;
            if(probe.active && observe(row,upper,duration)){
                motion=probe.start;hold=duration;probe.active=false;above.clear();event=true;
            }
        }
        if(upper.size()>=2){
            std::vector<double> x,y,z;
            for(auto &p:upper){x.push_back(p.x);y.push_back(p.y);}
            XY xy{median(x),median(y)};
            for(auto &p:upper) if(near(p,xy,.75))z.push_back(p.z);
            if(z.size()>=2){std::sort(z.begin(),z.end());above.push_back({frame,xy,quantile(z,.75)});}
        }
        if(history.size()==60) history.pop_front();
        history.push_back(row);
        return event?2:int(probe.active && !probe.samples.empty());
    }
};
