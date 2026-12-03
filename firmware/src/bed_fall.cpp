/* Portable counterpart of combined/point_height_fall.py for the ESP32 bridge. */
#include "bed_fall.h"
#include <algorithm>
#include <array>
#include <cmath>
#include <deque>
#include <limits>
#include <memory>
#include <new>
#include <vector>

namespace {
constexpr double pi = 3.14159265358979323846;
constexpr double range_step = .09384014489020331;
constexpr double radius = .55, nearby_radius = .75;
constexpr unsigned low_hold = 50;
constexpr size_t mask_side = 36, mask_cells = mask_side * mask_side * mask_side;
constexpr size_t mask_bytes = (mask_cells + 7) / 8, max_anchors = 512, max_points = 512;
constexpr size_t history_budget = 2048;
#ifdef HRS_SERVER_EMPTY
constexpr unsigned warm_frames = 80, training_frames = 100;
#else
constexpr unsigned warm_frames = 100, training_frames = 300;
#endif
constexpr size_t profile_tail = training_frames / 10;
constexpr unsigned mask_hits = training_frames * 3 / 10;
constexpr uint32_t profile_magic = 0x31464248; // HBF1, little-endian.
const double nan_value = std::numeric_limits<double>::quiet_NaN();

struct XY { double x, y; };
struct Point { double x, y, z, velocity; };
struct Low {
    float x, y, z;
    bool moving;
};
struct Matrix {
    double v[3][3];
};

double sq(double x) { return x*x; }
Matrix mul(const Matrix &a, const Matrix &b) {
    Matrix out{};
    for (unsigned i=0; i<3; ++i)
        for (unsigned j=0; j<3; ++j)
            for (unsigned k=0; k<3; ++k)
                out.v[i][j] += a.v[i][k] * b.v[k][j];
    return out;
}
Matrix rotation(const HrsBedConfig &c) {
    const double y=-c.yaw*pi/180, p=c.pitch*pi/180, r=c.roll*pi/180;
    const double cy=cos(y), sy=sin(y), cp=cos(p), sp=sin(p), cr=cos(r), sr=sin(r);
    const Matrix rz={{{cy,-sy,0},{sy,cy,0},{0,0,1}}};
    const Matrix rx={{{1,0,0},{0,cp,-sp},{0,sp,cp}}};
    const Matrix ry={{{cr,0,sr},{0,1,0},{-sr,0,cr}}};
    return mul(mul(rz,rx),ry);
}
template<class A> double distance2(const A &p, const XY &q) {
    return sq(p.x-q.x) + sq(p.y-q.y);
}
template<class A> bool near(const A &p, const XY &q, double r=radius) {
    return distance2(p,q) <= sq(r);
}

double quantile(const std::vector<double> &sorted, double q) {
    const double index=(sorted.size()-1)*q;
    const auto lo=static_cast<size_t>(index);
    const auto hi=std::min(lo+1, sorted.size()-1);
    return sorted[lo]+(sorted[hi]-sorted[lo])*(index-lo);
}
double median(std::vector<double> &x) {
    std::sort(x.begin(), x.end());
    return quantile(x,.5);
}
double spread(std::vector<double> &x) {
    std::sort(x.begin(),x.end());
    return quantile(x,.9)-quantile(x,.1);
}
template<class A> double height75(const std::vector<A> &points) {
    std::vector<double> z;
    z.reserve(points.size());
    for (const auto &p : points) z.push_back(p.z);
    std::sort(z.begin(),z.end());
    return quantile(z,.75);
}
size_t axis_length(double a, double b) {
    return std::max(2, std::min(81, static_cast<int>(ceil((b-a)/.25))+1));
}
int mask_index(const PMPoint &point) {
    const double x=floorf(point.x/.20f)+18;
    const double y=floorf(point.y/.20f)+18;
    const double z=floorf(point.z/.20f)+18;
    if (!(x>=0 && x<mask_side && y>=0 && y<mask_side && z>=0 && z<mask_side)) return -1;
    return (static_cast<int>(x)*mask_side+static_cast<int>(y))*mask_side+static_cast<int>(z);
}
struct Run {
    bool active=false;
    uint32_t start=0;
    unsigned frames=0;
    void update(uint32_t frame, bool observed) {
        if (!observed) { active=false; frames=0; return; }
        if (!active) start=frame;
        active=true;
        frames=frame-start;
    }
};

struct Weights {
    float diagonal=0;
    std::array<float,66> real{}, imag{};
};
constexpr size_t weight_bins = 34;

struct FloorSample {
    bool valid=false;
    double x=0, y=0, height=0, power=0;
};
struct Motion {
    bool valid=false;
    XY center{};
    double height=0, power=0;
};
struct History {
    uint32_t frame;
    double power;
    std::vector<Low> low;
};
struct High {
    uint32_t frame;
    XY center;
    double height;
};
struct FloorReading {
    double height;
    bool extra, raised;
};
struct WiderReading {
    FloorSample sample;
    bool raised;
};
struct Descent {
    uint32_t frame=0;
    XY anchor{};
    double height=0;
    unsigned baseline=0, recovery=0, missed=0, unobserved=0;
    std::deque<bool> hits;
    Run local_run;
};
struct Variation {
    double reference=nan_value, early_reference=nan_value;
    unsigned raised=0, initial_extra=0, sparse=0;
    bool has_nearby_reference=false;
    XY nearby_reference{};
    std::deque<FloorReading> samples;
    std::deque<WiderReading> nearby;
    Run local_run, nearby_run;
};

#ifdef HRS_HYBRID
#include "below_floor.inc"
BelowDetector below_detector;
std::vector<Point> below_upper;
#ifdef HRS_HYBRID
bool mattress_point=false;
double mattress_anchor[3]{};
#endif
double mirrored_height=nan_value;
#endif

class Detector {
public:
    bool configure(const HrsBedConfig &setting);
    void break_stream();
#ifdef HRS_HYBRID
    bool mattress_grid_point(double x,double y,double z,const double *anchor) const;
#endif
    size_t profile_size() const;
#ifdef HRS_SERVER_EMPTY
    unsigned trained() const {return train_frames;}
    double new_floor_db() const {return power_frames==0 ? power_db : nan_value;}
    bool standing(const PMPoint *points,size_t count,const double *motion) const {
        for(size_t i=0;i<count;++i){
            const PMPoint &raw=points[i];
            const Point p=transform(raw.x,raw.y,raw.z,raw.velocity);
            if(!in_zone(p) || !(p.z>=1. && p.z<=2.)) continue;
            const double r=sqrt(sq(double(raw.x))+sq(double(raw.y))+sq(double(raw.z)));
            if(!std::isfinite(r) || r>4.) continue;
            const int bin=int(std::nearbyint(r/range_step));
            for(int b=std::max(4,bin-1);b<=std::min(37,bin+1);++b)
                if(motion[b-4]>=6.) return true;
        }
        return false;
    }
#endif
    bool restore(const uint8_t *profile, size_t size);
    bool serialize(uint8_t *profile, size_t size) const;
    HrsBedResult step(uint32_t frame,const int16_t *iq,const PMPoint *points,size_t count);
    int phase=HRS_BED_UNCONFIGURED;
    double local_height=nan_value;

private:
    Point transform(double x,double y,double z,double v) const;
    bool in_zone(const Point &p) const;
    std::vector<Low> close_floor(const std::vector<Low> &low,XY anchor,bool wider=false) const;
    unsigned upper_count(const std::vector<Point> &upper, XY anchor, double width=radius) const;
    FloorSample sample(const std::vector<Low> &p,double db) const;
    Motion motion(const std::deque<WiderReading> &data,size_t start,size_t stop) const;
    bool quiet_nearby(uint32_t frame,XY anchor, XY &reference) const;
    double quiet_height(uint32_t frame,XY anchor,unsigned exclusion=20,unsigned minimum=40) const;
    template<class Visitor> void visit_floor(Visitor visit) const;
    bool make_weights();
    void push_power(const int16_t *iq);
    void train(const PMPoint *points,size_t count,const std::vector<Low> &low);
    bool scene_present(uint32_t frame,double height);
    void judge(uint32_t frame,const std::vector<Low> &low,const std::vector<Point> &upper,HrsBedResult &out);
    HrsBedEvidence height_evidence(unsigned age,double raw_height,bool may_return) const;
    HrsBedEvidence nearby_evidence(unsigned age) const;
    void remember(uint32_t frame,const std::vector<Low> &low,const std::vector<Point> &upper);

    HrsBedConfig cfg{};
    Matrix rot{};
    double floor_max=.18, upper_min=.38;
    std::vector<XY> anchors;
    std::vector<uint16_t> reference_counts;
    std::array<uint8_t,mask_bytes> mask{};
    // Allocate only the occupied parts of the 36^3 lattice during learning.
    std::array<std::unique_ptr<uint8_t[]>,(mask_cells+255)/256> training_counts;
    void clear_counts() { for(auto &page:training_counts) page.reset(); }
    std::unique_ptr<uint16_t[]> training_heaps;
    unsigned train_frames=0, wait_frames=0, power_frames=0;
    bool have_frame=false, pending=false, varying=false, confirmed=false;
    uint32_t previous_frame=0;
    unsigned clear_frames=0;
    double power_sum=0, power_db=nan_value;
#ifdef HRS_COMPACT_FLOOR_WEIGHTS
    std::array<uint8_t,weight_bins> weight_index{};
    std::unique_ptr<Weights[]> weights;
#else
    std::array<Weights,weight_bins> weights{};
#endif
    size_t have_bins=0;
    std::deque<High> high;
    std::deque<History> history;
    size_t history_size=0;
    Descent descent;
    Variation variation;
    struct SceneSample { uint32_t frame; double height, power; };
    std::deque<SceneSample> scene;
    int seen_state=-1, scene_state=-1;
    uint32_t scene_since=0;
    double empty_power=nan_value;
};

Point Detector::transform(double x,double y,double z,double v) const {
    return {rot.v[0][0]*x+rot.v[0][1]*y+rot.v[0][2]*z+cfg.x,
            rot.v[1][0]*x+rot.v[1][1]*y+rot.v[1][2]*z+cfg.y,
            rot.v[2][0]*x+rot.v[2][1]*y+rot.v[2][2]*z+cfg.z,v};
}

bool Detector::in_zone(const Point &p) const {
    return p.x>=cfg.left-cfg.margin && p.x<=cfg.right+cfg.margin &&
           p.y>=cfg.front && p.y<=cfg.back;
}

bool Detector::configure(const HrsBedConfig &setting) {
    const double values[]={setting.x,setting.y,setting.z,setting.yaw,setting.pitch,setting.roll,
                           setting.left,setting.right,setting.front,setting.back,setting.margin,setting.height};
    for (double value: values) if (!std::isfinite(value) || fabs(value)>1000) return false;
    if (fabs(setting.yaw)>360 || fabs(setting.pitch)>360 || fabs(setting.roll)>360 ||
        setting.left>=setting.right || setting.front>=setting.back ||
        setting.margin<.1 || setting.margin>2 ||
        (setting.height!=0 && (setting.height<.25 || setting.height>1.5))) return false;
    const size_t nx=axis_length(setting.left-setting.margin,setting.right+setting.margin);
    const size_t ny=axis_length(setting.front,setting.back);
    if (nx*ny>max_anchors) return false;

    const HrsBedConfig previous_config=cfg;
    const Matrix previous_rotation=rot;
    cfg=setting;
    rot=rotation(cfg);
    if (!make_weights()) {
        cfg=previous_config;
        rot=previous_rotation;
        return false;
    }
    const double h=cfg.height>0 ? cfg.height : .30;
    floor_max=std::min(.35,h-.12);
    upper_min=std::max(.38,h+.06);
    anchors.clear();
    const double x0=cfg.left-cfg.margin,x1=cfg.right+cfg.margin;
    for (size_t j=0;j<ny;++j)
        for (size_t i=0;i<nx;++i)
            anchors.push_back({i==nx-1 ? x1 : x0+i*((x1-x0)/(nx-1)),
                               j==ny-1 ? cfg.back : cfg.front+j*((cfg.back-cfg.front)/(ny-1))});
    reference_counts.assign(anchors.size(),0);
    mask.fill(0);
    phase=HRS_BED_WAITING;
    break_stream();
    return true;
}

void Detector::break_stream() {
    have_frame=false;
    pending=varying=confirmed=false;
    clear_frames=0;
    high.clear();
    history.clear();
    history_size=0;
    power_frames=0;
    power_sum=0;
    power_db=nan_value;
    scene.clear();
    seen_state=scene_state=-1;
    empty_power=nan_value;
    if (phase==HRS_BED_WAITING || phase==HRS_BED_LEARNING) {
        mask.fill(0);
        clear_counts();
        training_heaps.reset();
        phase=HRS_BED_WAITING;
        train_frames=wait_frames=0;
    }
}

size_t Detector::profile_size() const {
    return phase==HRS_BED_UNCONFIGURED ? 0 : 4+mask.size()+reference_counts.size()*2;
}
bool Detector::restore(const uint8_t *profile,size_t size) {
    if (!profile || !size || size!=profile_size() ||
        (profile[0] | (uint32_t(profile[1])<<8) | (uint32_t(profile[2])<<16) | (uint32_t(profile[3])<<24))!=profile_magic)
        return false;
    const uint8_t *end=profile+4+mask.size();
    for (size_t i=0;i<reference_counts.size();++i)
        if ((end[2*i] | (unsigned(end[2*i+1])<<8))>max_points) return false;
    std::copy(profile+4,end,mask.begin());
    for (size_t i=0;i<reference_counts.size();++i)
        reference_counts[i]=end[2*i] | (unsigned(end[2*i+1])<<8);
    training_heaps.reset();
    clear_counts();
    phase=HRS_BED_READY;
    break_stream();
    return true;
}
bool Detector::serialize(uint8_t *profile,size_t size) const {
    if (phase!=HRS_BED_READY || !profile || size!=profile_size()) return false;
    for (unsigned i=0;i<4;++i) profile[i]=profile_magic>>(8*i);
    std::copy(mask.begin(),mask.end(),profile+4);
    uint8_t *end=profile+4+mask.size();
    for (size_t i=0;i<reference_counts.size();++i) {
        end[2*i]=reference_counts[i]&255;
        end[2*i+1]=reference_counts[i]>>8;
    }
    return true;
}

template<class Visitor>
void Detector::visit_floor(Visitor visit) const {
    static constexpr int ax[]={1,1,0,0,3,3,2,2,1,1,0,0};
    static constexpr int az[]={1,0,1,0,3,2,3,2,3,2,3,2};
    const double limit=cos(50*pi/180);
    const double low_top=cfg.height>0 ? std::min(.35,cfg.height-.12) : .35;
    // Sum the steering Gram matrix over floor voxels; this evaluates the same
    // total power without reconstructing angles that the detector never uses.
    for (int a=-50;a<=50;a+=4) {
        for (int e=-50;e<=50;e+=4) {
            const double elevation=e*pi/180, azimuth=a*pi/180, c=cos(elevation);
            const double dx=c*sin(azimuth), dy=c*cos(azimuth), dz=sin(elevation);
            if (dy<limit-1e-15) continue;
            std::array<float,12> sr, si;
            for (size_t i=0;i<12;++i) {
                const double phase=-pi*(dx*ax[i]+dz*az[i]);
                sr[i]=cos(phase)/12;
                si[i]=sin(phase)/12;
            }
            for (size_t bin=0;bin<weight_bins;++bin) {
                const double r=(bin+4)*range_step;
                const Point p=transform(r*dx,r*dy,r*dz,0);
                if (!in_zone(p) || p.z<-.25 || p.z>low_top || (p.x>=cfg.left && p.x<=cfg.right)) continue;
                visit(bin,sr,si);
            }
        }
    }
}

bool Detector::make_weights() {
#ifdef HRS_COMPACT_FLOOR_WEIGHTS
    // Geometry changes at configuration time. Preserve every coefficient and
    // summation order, allocating only the rows reached by this installation.
    std::array<uint8_t,weight_bins> next_index{};
    size_t count=0;
    visit_floor([&](size_t bin, const std::array<float,12>&, const std::array<float,12>&) {
        if (!next_index[bin]) next_index[bin]=static_cast<uint8_t>(++count);
    });
    if (count!=have_bins) {
        std::unique_ptr<Weights[]> next(count ? new(std::nothrow) Weights[count]{} : nullptr);
        if (count && !next) return false;
        weights.swap(next);
    } else if (count) {
        std::fill_n(weights.get(),count,Weights{});
    }
    weight_index=next_index;
    have_bins=count;
#else
    weights.fill(Weights{});
    have_bins=0;
#endif
    visit_floor([&](size_t bin, const std::array<float,12> &sr, const std::array<float,12> &si) {
#ifdef HRS_COMPACT_FLOOR_WEIGHTS
        Weights &w=weights[weight_index[bin]-1];
#else
        Weights &w=weights[bin];
#endif
        w.diagonal+=1.f/144.f;
        size_t k=0;
        for (size_t i=0;i<12;++i)
            for (size_t j=i+1;j<12;++j,++k) {
                w.real[k]+=2*(sr[i]*sr[j]+si[i]*si[j]);
                w.imag[k]+=2*(si[i]*sr[j]-sr[i]*si[j]);
            }
    });
#ifndef HRS_COMPACT_FLOOR_WEIGHTS
    for (const Weights &w: weights) if (w.diagonal>0) ++have_bins;
#endif
    return true;
}

void Detector::push_power(const int16_t *iq) {
    if (!have_bins) return;
    for (size_t bin=0;bin<weight_bins;++bin) {
#ifdef HRS_COMPACT_FLOOR_WEIGHTS
        if (!weight_index[bin]) continue;
        const Weights &w=weights[weight_index[bin]-1];
#else
        const Weights &w=weights[bin];
#endif
        if (w.diagonal==0) continue;
        std::array<float,12> re, im;
        for (size_t i=0;i<12;++i) {
            im[i]=iq[((bin+4)*12+i)*2];
            re[i]=iq[((bin+4)*12+i)*2+1];
        }
        float power=0;
        size_t k=0;
        for (size_t i=0;i<12;++i) {
            power+=w.diagonal*(re[i]*re[i]+im[i]*im[i]);
            for (size_t j=i+1;j<12;++j,++k)
                power+=w.real[k]*(re[i]*re[j]+im[i]*im[j])-w.imag[k]*(im[i]*re[j]-re[i]*im[j]);
        }
        power_sum+=std::max(0.f,power);
    }
    if (++power_frames==5) {
        power_db=10*log10(1+power_sum/5);
        power_frames=0;
        power_sum=0;
    }
}

bool Detector::scene_present(uint32_t frame,double height) {
    scene.push_back({frame,height,power_db});
    while (frame-scene.front().frame>=20) scene.pop_front();
    if (scene.size()<15) return scene_state==1;
    std::vector<double> heights, powers;
    const double upper=std::max(.24,(cfg.height>0 ? cfg.height : .30)+.04);
    unsigned count_high=0;
    for (const auto &v: scene) {
        if (std::isfinite(v.height)) {
            heights.push_back(v.height);
            count_high+=v.height>=upper;
        }
        if (std::isfinite(v.power)) powers.push_back(v.power);
    }
    const double power=powers.size()>=10 ? median(powers) : nan_value;
    const bool changing=powers.size()>=10 && quantile(powers,.9)-quantile(powers,.1)>=.5;
    const bool floor_motion=heights.size()>=10 && spread(heights)>=.018;
    const bool remains=scene_state==1 && heights.size()>=10 && empty_power-power>=1.8;
    int evidence=-1;
    if (count_high>=10 || (changing && floor_motion) || remains) evidence=1;
    else if (std::isfinite(power) && count_high<=2 && !(changing && heights.size()>=4)) evidence=0;
    if (evidence!=seen_state) {
        seen_state=evidence;
        scene_since=frame;
    }
    if (evidence!=-1 && frame-scene_since>=30) scene_state=evidence;
    if (scene_state==0 && evidence==0 && std::isfinite(power) && !changing && frame-scene_since>=60)
        empty_power=std::isfinite(empty_power) ? .995*empty_power+.005*power : power;
    return scene_state==1;
}

void Detector::train(const PMPoint *points,size_t count,const std::vector<Low> &low) {
    std::vector<int> keys;
    keys.reserve(count);
    for (size_t i=0;i<count;++i) {
        const int n=mask_index(points[i]);
        if (n>=0) keys.push_back(n);
    }
    std::sort(keys.begin(),keys.end());
    keys.erase(std::unique(keys.begin(),keys.end()),keys.end());
    for (int n: keys) {
        auto &page=training_counts[unsigned(n)/256];
        if(!page) page.reset(new(std::nothrow) uint8_t[256]{});
        if(!page) {clear_counts();training_heaps.reset();phase=HRS_BED_RESOURCE_ERROR;return;}
        auto &hits=page[unsigned(n)%256];
        if(hits<mask_hits && ++hits==mask_hits) mask[n/8] |= 1U<<(n%8);
    }
    for (size_t i=0;i<anchors.size();++i) {
        uint16_t hits=0;
        for (const auto &p: low) hits+=near(p,anchors[i]);
        uint16_t *heap=training_heaps.get()+profile_tail*i;
        // Keep the upper decile to reconstruct quantile(.9, method="higher").
        const auto order=std::greater<uint16_t>();
        if (hits>heap[0]) {
            std::pop_heap(heap,heap+profile_tail,order);
            heap[profile_tail-1]=hits;
            std::push_heap(heap,heap+profile_tail,order);
        }
    }
    if (++train_frames!=training_frames) return;
    for (size_t i=0;i<anchors.size();++i) reference_counts[i]=training_heaps[profile_tail*i];
    clear_counts();
    training_heaps.reset();
    phase=HRS_BED_READY;
}

#ifdef HRS_HYBRID
bool Detector::mattress_grid_point(double x,double y,double z,const double *anchor) const {
    const auto p=transform(x,y,z,0);
    const double dx=p.x-anchor[0],dy=p.y-anchor[1],dz=p.z-anchor[2];
    return dx*dx+dy*dy+dz*dz<=.20*.20 && p.x>=cfg.left && p.x<=cfg.right &&
        p.y>=cfg.front && p.y<=cfg.back && p.z>=cfg.height-.05 && p.z<=cfg.height+.50;
}
#endif

std::vector<Low> Detector::close_floor(const std::vector<Low> &low,XY anchor,bool wider) const {
    std::vector<Low> p;
    for (const Low &v: low)
        if ((!wider || v.moving) && near(v,anchor,wider ? nearby_radius : radius)) p.push_back(v);
    return p;
}
unsigned Detector::upper_count(const std::vector<Point> &upper,XY anchor,double width) const {
    return std::count_if(upper.begin(),upper.end(),[&](const Point &p) {return near(p,anchor,width);});
}

FloorSample Detector::sample(const std::vector<Low> &points,double db) const {
    FloorSample out;
    if (points.size()<2 || !std::isfinite(db)) return out;
    std::vector<double> xs, ys;
    for (const auto &p: points) {
        xs.push_back(p.x);
        ys.push_back(p.y);
    }
    out.valid=true;
    out.x=median(xs);
    out.y=median(ys);
    out.height=height75(points);
    out.power=db;
    return out;
}

Motion Detector::motion(const std::deque<WiderReading> &data,size_t start,size_t stop) const {
    Motion result;
    std::vector<double> x,y,h,p,t;
    double mean_time=0, mean_power=0;
    for (size_t i=start;i<stop;++i) if (data[i].sample.valid) {
        const auto &s=data[i].sample;
        x.push_back(s.x);
        y.push_back(s.y);
        h.push_back(s.height);
        p.push_back(s.power);
        t.push_back(i-start);
        mean_time+=t.back();
        mean_power+=p.back();
    }
    if (p.size()<.8*(stop-start) || p.size()<2) return result;
    mean_time/=p.size();
    mean_power/=p.size();
    double tt=0, tp=0;
    for (size_t i=0;i<p.size();++i) {
        tt+=sq(t[i]-mean_time);
        tp+=(t[i]-mean_time)*(p[i]-mean_power);
    }
    for (size_t i=0;i<p.size();++i) p[i]-=mean_power+(tp/tt)*(t[i]-mean_time);
    result.valid=true;
    result.center={median(x),median(y)};
    result.height=spread(h);
    result.power=spread(p);
    return result;
}

bool Detector::quiet_nearby(uint32_t frame,XY anchor,XY &reference) const {
    std::deque<WiderReading> samples;
    for (const auto &row: history) if (frame-row.frame>=20 && frame-row.frame<=60)
        samples.push_back({sample(close_floor(row.low,anchor,true),row.power),false});
    if (samples.size()<36) return false;
    const Motion a=motion(samples,0,samples.size()/2);
    const Motion b=motion(samples,samples.size()/2,samples.size());
    if (!a.valid || !b.valid || a.height>.01 || b.height>.01 || a.power>.025 || b.power>.025 ||
        !near(a.center,b.center,.20)) return false;
    reference={(a.center.x+b.center.x)/2,(a.center.y+b.center.y)/2};
    return true;
}

double Detector::quiet_height(uint32_t frame,XY anchor,unsigned exclusion,unsigned minimum) const {
    std::vector<double> h;
    for (const auto &row: history) if (frame-row.frame>=exclusion && frame-row.frame<=80) {
        const auto points=close_floor(row.low,anchor);
        if (points.size()>=2) h.push_back(height75(points));
    }
    if (h.size()<minimum) return nan_value;
    return spread(h)<=.01 ? quantile(h,.5) : nan_value;
}

HrsBedEvidence Detector::height_evidence(unsigned age,double raw_height,bool may_return) const {
    const auto &rows=variation.samples;
    if (age<60 || !std::isfinite(raw_height) || rows.size()<40) return HRS_BED_NO_EVENT;
    if (std::any_of(rows.begin(),rows.end(),[](const FloorReading &r) {return r.raised;}))
        return HRS_BED_NO_EVENT;
    unsigned coverage[2]={}, extra[2]={};
    double centers[2]={};
    for (size_t half=0;half<2;++half) {
        std::vector<double> h;
        for (size_t i=half*20;i<(half+1)*20;++i) {
            const auto &r=rows[i];
            if (std::isfinite(r.height)) h.push_back(r.height);
            extra[half]+=r.extra;
        }
        if (h.size()<16 || spread(h)<.01) return HRS_BED_NO_EVENT;
        coverage[half]=h.size();
        centers[half]=quantile(h,.5);
    }
    const bool dense=std::min(coverage[0],coverage[1])>=18;
    if (dense && age<100 && std::min(extra[0],extra[1])>=3 && extra[0]+extra[1]>=8)
        return HRS_BED_HEIGHT_VARIATION;
    if (dense && age>=80 && age<140 && std::isfinite(variation.reference) && variation.initial_extra>=2) {
        const double a=centers[0]-variation.reference, b=centers[1]-variation.reference;
        if (a*b>0 && std::min(fabs(a),fabs(b))>=.018) return HRS_BED_HEIGHT_SHIFT;
    }
    if (may_return && age>=100 && std::min(extra[0],extra[1])>=8 &&
        variation.early_reference-std::max(centers[0],centers[1])>=.10)
        return HRS_BED_FLOOR_RETURN;
    return HRS_BED_NO_EVENT;
}

HrsBedEvidence Detector::nearby_evidence(unsigned age) const {
    const auto &rows=variation.nearby;
    if (age<60 || age>=100 || rows.size()<40 || !rows.back().sample.valid)
        return HRS_BED_NO_EVENT;
    if (std::any_of(rows.begin(),rows.end(),[](const WiderReading &r) {return r.raised;}))
        return HRS_BED_NO_EVENT;
    for (size_t half=0;half<2;++half) {
        const Motion v=motion(rows,half*20,(half+1)*20);
        if (!v.valid || !near(v.center,variation.nearby_reference,.20) || v.height<.015 || v.power<.08)
            return HRS_BED_NO_EVENT;
    }
    return HRS_BED_HEIGHT_POWER;
}

void Detector::judge(uint32_t frame,const std::vector<Low> &low,const std::vector<Point> &upper,HrsBedResult &out) {
    if (confirmed) {
        const unsigned threshold=std::max(3U,descent.baseline+2);
        clear_frames=close_floor(low,descent.anchor).size()<threshold ? clear_frames+1 : 0;
        if (clear_frames>=10) { confirmed=false; clear_frames=0; }
    }
    if (!pending && !confirmed && high.size()>=3) {
        const XY anchor=high.back().center;
        std::vector<double> previous;
        for (const auto &h: high) if (near(h.center,anchor)) previous.push_back(h.height);
        const auto close=close_floor(low,anchor);
        if (previous.size()>=3 && close.size()>=2 && upper_count(upper,anchor)<2) {
            const double height=median(previous);
            if (height-height75(close)>=.25) {
                const auto closest=std::min_element(anchors.begin(),anchors.end(),[&](const XY &a,const XY &b) {
                    return distance2(a,anchor)<distance2(b,anchor);
                });
                descent=Descent{};
                descent.frame=frame;
                descent.anchor=anchor;
                descent.height=height;
                descent.baseline=reference_counts[closest-anchors.begin()];
                pending=varying=true;
                variation=Variation{};
                variation.reference=quiet_height(frame,anchor);
                variation.early_reference=std::isfinite(variation.reference) ?
                    variation.reference : quiet_height(frame,anchor,40,36);
                variation.has_nearby_reference=std::isfinite(power_db) &&
                    quiet_nearby(frame,anchor,variation.nearby_reference);
            }
        }
    }

    if (!pending && !varying) return;
    const auto close=close_floor(low,descent.anchor);
    const bool raised=upper_count(upper,descent.anchor)>=2;
    const unsigned age=frame-descent.frame;
    const bool extra=close.size()>=std::max(3U,descent.baseline+2) && !raised;
    unsigned held=0;
    if (pending) {
        descent.recovery=raised ? descent.recovery+1 : 0;
        descent.hits.push_back(extra);
        if (descent.hits.size()>20) descent.hits.pop_front();
        descent.local_run.update(frame,!close.empty() && !raised);
        const unsigned hits=std::count(descent.hits.begin(),descent.hits.end(),true);
        if (!descent.local_run.active) descent.unobserved=0;
        held=descent.local_run.frames-descent.unobserved;
        if (descent.recovery>=3 || age>=70) pending=false;
        else if (held>=low_hold && descent.hits.size()==20 && extra && hits>=16)
            out.evidence=HRS_BED_POINT_COUNT;
    }
    if (!out.evidence && varying) {
        auto &v=variation;
        v.raised=raised ? v.raised+1 : 0;
        unsigned deadline=std::isfinite(v.reference) && v.initial_extra>=2 ? 140 : 100;
        if (age<60 && close.size()<2) ++v.sparse;
        const bool may_return=std::isfinite(v.early_reference) && v.sparse>=20;
        if (may_return) deadline=220;
        if (age>=deadline || v.raised>=3) varying=false;
        else {
            const double height=close.size()>=2 ? height75(close) : nan_value;
            if (age<20 && extra) ++v.initial_extra;
            v.samples.push_back({height,extra,raised});
            if (v.samples.size()>40) v.samples.pop_front();
            v.local_run.update(frame,!close.empty() && !raised);
            held=v.local_run.frames;
            if (held>=low_hold) out.evidence=height_evidence(age,height,may_return);
            if (v.has_nearby_reference) {
                const auto wider=close_floor(low,descent.anchor,true);
                const bool nearby_raised=upper_count(upper,descent.anchor,nearby_radius)>=2;
                v.nearby.push_back({sample(wider,power_db),nearby_raised});
                if (v.nearby.size()>40) v.nearby.pop_front();
                v.nearby_run.update(frame,!wider.empty() && !nearby_raised);
                if (!out.evidence && v.nearby_run.frames>=low_hold) {
                    out.evidence=nearby_evidence(age);
                    held=v.nearby_run.frames;
                }
            }
        }
    }
    if (out.evidence) {
        out.motion_frame=descent.frame;
        out.hold_frames=held;
        pending=varying=false;
        confirmed=true;
        clear_frames=0;
    }
    out.pending=pending || (varying && (variation.local_run.active || variation.nearby_run.active));
}

void Detector::remember(uint32_t frame,const std::vector<Low> &low,const std::vector<Point> &upper) {
    if (history.size()==80) {
        history_size-=history.front().low.size();
        history.pop_front();
    }
    if (history_size+low.size()>history_budget) {
        // Do not raise alerts based on an incomplete history.
        phase=HRS_BED_RESOURCE_ERROR;
        break_stream();
        return;
    }
    history.push_back({frame,power_db,low});
    history_size+=low.size();
    while (!high.empty() && frame-high.front().frame>=8) high.pop_front();
    if (upper.size()<2) return;
    std::vector<double> xs,ys;
    for (const auto &p: upper) {
        xs.push_back(p.x);
        ys.push_back(p.y);
    }
    const XY center{median(xs),median(ys)};
    std::vector<Point> local;
    for (const auto &p: upper) if (near(p,center)) local.push_back(p);
    if (local.size()>=2) high.push_back({frame,center,height75(local)});
}

HrsBedResult Detector::step(uint32_t frame,const int16_t *iq,const PMPoint *points,size_t count) {
    HrsBedResult result{phase,0,HRS_BED_NO_EVENT,0,0,nan_value};
    if (phase==HRS_BED_UNCONFIGURED || phase==HRS_BED_RESOURCE_ERROR) return result;
    if (!iq || count>max_points || (count && !points)) {
        break_stream();
        result.phase=phase;
        return result;
    }
    const uint32_t advance=have_frame ? frame-previous_frame : 1;
#ifdef HRS_HYBRID
    mattress_point=false;
#endif

    std::vector<Low> low;
    std::vector<Point> upper, moving;
    #ifdef HRS_HYBRID
    std::vector<double> below;bool any_raw_moving=false;
    #endif
    for (size_t i=0;i<count;++i) {
        const PMPoint &raw=points[i];
        if (sqrtf(raw.x*raw.x+raw.y*raw.y+raw.z*raw.z)>3.5f) continue;
        const Point p=transform(raw.x,raw.y,raw.z,raw.velocity);
        #ifdef HRS_HYBRID
        if(p.z<-.25) below.push_back(p.z);
        if(p.z>=-.25 && p.z<=2.3 && fabs(p.velocity)>=.15) any_raw_moving=true;
        #endif
        if (!in_zone(p) || !(p.z>=-.25 && p.z<=2.3)) continue;
        const bool moves=fabs(p.velocity)>=.15;
        if (p.z>=-.15 && p.z<=floor_max)
            low.push_back({static_cast<float>(p.x),static_cast<float>(p.y),static_cast<float>(p.z),moves});
        if (moves) moving.push_back(p);
        if (phase==HRS_BED_READY && moves && p.z>=upper_min) {
            const int key=mask_index(raw);
            if (key>=0 && !(mask[key/8] & (1U<<(key%8)))) upper.push_back(p);
        }
    }

#ifdef HRS_HYBRID
    {
        std::vector<double> xyz[3];
        for (const auto &p:moving) {
            if (p.x<cfg.left || p.x>cfg.right || p.z<cfg.height-.05 || p.z>cfg.height+.50) continue;
            xyz[0].push_back(p.x);xyz[1].push_back(p.y);xyz[2].push_back(p.z);
        }
        if (!xyz[0].empty()) {
            const double mid[]={median(xyz[0]),median(xyz[1]),median(xyz[2])};
            double nearest=INFINITY;
            for (const auto &p:moving) {
                if (p.x<cfg.left || p.x>cfg.right || p.z<cfg.height-.05 || p.z>cfg.height+.50) continue;
                const double x=p.x-mid[0], y=p.y-mid[1], z=p.z-mid[2], d=x*x+y*y+z*z;
                if (d<nearest) {
                    mattress_anchor[0]=p.x;mattress_anchor[1]=p.y;mattress_anchor[2]=p.z;
                    nearest=d;
                }
            }
            mattress_point=true;
        }
    }
#endif
    if (advance!=1) {
#ifdef HRS_HYBRID
        const bool retain=phase==HRS_BED_READY && pending && descent.local_run.active &&
            !descent.hits.empty() && descent.hits.back() && advance>=2 && advance<=3 &&
            descent.missed+advance-1<=2 && upper_count(upper,descent.anchor)<2 &&
            close_floor(low,descent.anchor).size()>=std::max(3U,descent.baseline+2);
#endif
        break_stream();
#ifdef HRS_HYBRID
        if (retain) {
            // Match the GUI: both sides must show excess floor points at the same
            // location. No elapsed interval across the gap counts toward five seconds.
            descent.missed+=advance-1;
            descent.unobserved+=advance;
            for (uint32_t i=1;i<advance;++i) {
                descent.hits.push_back(false);
                if (descent.hits.size()>20) descent.hits.pop_front();
            }
            pending=true;
        }
#endif
    }
    have_frame=true;
    previous_frame=frame;
    const double height=moving.empty() ? nan_value : height75(moving);
    local_height=height;
    #ifdef HRS_HYBRID
    below_upper=upper;mirrored_height=nan_value;
    if(!any_raw_moving && !below.empty()){std::sort(below.begin(),below.end());mirrored_height=quantile(below,.75);}
    #endif
    if (phase==HRS_BED_WAITING && wait_frames<warm_frames) {
        ++wait_frames;
        scene_present(frame,height);
        return result;
    }
    if (phase==HRS_BED_WAITING) {
        clear_counts();
        training_heaps.reset(new(std::nothrow) uint16_t[anchors.size()*profile_tail]{});
        if (!training_heaps) {
            clear_counts();
            training_heaps.reset();
            phase=HRS_BED_RESOURCE_ERROR;
            result.phase=phase;
            return result;
        }
        phase=HRS_BED_LEARNING;
    }

    push_power(iq);
    if (phase==HRS_BED_LEARNING) {
        if (scene_present(frame,height)) break_stream();
        else train(points,count,low);
    }
    if (phase==HRS_BED_READY) {
#ifndef HRS_SERVER_EMPTY
        judge(frame,low,upper,result);
        remember(frame,low,upper);
        if (phase==HRS_BED_RESOURCE_ERROR) result={phase,0,HRS_BED_NO_EVENT,0,0,nan_value};
#endif
    }
    result.phase=phase;
    result.floor_power_db=power_db;
    return result;
}
Detector detector;
} // namespace

int hrs_bed_configure(const HrsBedConfig *config) {
    return config && detector.configure(*config);
}
void hrs_bed_break_stream() { detector.break_stream(); }
size_t hrs_bed_profile_size() { return detector.profile_size(); }
int hrs_bed_read_profile(const uint8_t *profile,size_t size) { return detector.restore(profile,size); }
int hrs_bed_write_profile(uint8_t *profile,size_t size) { return detector.serialize(profile,size); }
HrsBedResult hrs_bed_step(uint32_t n,const int16_t *iq,const PMPoint *points,size_t count) {
    return detector.step(n,iq,points,count);
}
int hrs_bed_phase() { return detector.phase; }
#ifdef HRS_SERVER_EMPTY
unsigned hrs_bed_training_frames(){return detector.trained();}
double hrs_bed_new_floor_db(){return detector.new_floor_db();}
int hrs_bed_standing(const PMPoint *p,size_t n,const double *motion){return detector.standing(p,n,motion);}
#endif

double hrs_bed_local_height() { return detector.local_height; }
#ifdef HRS_HYBRID
const double *hrs_bed_mattress_point() { return mattress_point ? mattress_anchor : nullptr; }
bool hrs_bed_mattress_grid_point(double x,double y,double z,const double *anchor) {
    return detector.mattress_grid_point(x,y,z,anchor);
}
#endif

#ifdef HRS_HYBRID
void hrs_below_reset(){ below_detector=BelowDetector{}; }
int hrs_below_step(uint32_t frame,const double *power,double middle,int existing,uint32_t *start,uint32_t *hold){
    return below_detector.step(frame,below_upper,mirrored_height,power,middle,existing,*start,*hold);
}
#endif
