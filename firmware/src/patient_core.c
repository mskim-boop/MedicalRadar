/* Experimental, baseline-free feature extraction. No calibrated BPM or patient
 * identity is generated here. Deployment accuracy requires labelled validation. */
#include "patient_core.h"
#include <math.h>
#include <string.h>
#include <stdlib.h>
#define PI 3.14159265358979323846f
static PMConfig cfg={1.8f,-25,0,-.4f,.4f,0,1.9f,.3f,.8f,0};
static float previous[PM_BINS][PM_RX],energy[PM_BINS][PM_RX];
static float noise_floor[PM_RX];
static float histories[PM_RX][PM_WINDOW],amplitudes[PM_RX][PM_WINDOW];
static float phase[PM_RX];
static unsigned char good_samples[PM_RX][PM_WINDOW];
static float micro_step[PM_BINS][PM_RX],micro_power[PM_BINS][PM_RX],micro_cross[PM_BINS][6];
static uint32_t last_micro,last_body;
static int weak_run,micro_streak;
static float body_range;
static uint32_t last_frame,frames,seq,last_motion,drop_at,latch_until;
static int selected=-1,filled,head,quiet,periodic,have_last,low_count;
static int physiological_streak,confirmed_presence;
static float heights[10];
static int height_count,height_head;
static float point_ranges[5];
static int point_count,point_head;
static PMResult output;

static float clamp(float x,float a,float b){return x<a?a:(x>b?b:x);}
static float wrap(float x){while(x>PI)x-=2*PI;while(x<-PI)x+=2*PI;return x;}
static float med(float *a,int n){int i,j;float t;for(i=1;i<n;i++){t=a[i];j=i-1;while(j>=0&&a[j]>t){a[j+1]=a[j];j--;}a[j+1]=t;}return a[n/2];}
void pm_reset(void){
 memset(previous,0,sizeof(previous));memset(energy,0,sizeof(energy));
 memset(histories,0,sizeof(histories));memset(amplitudes,0,sizeof(amplitudes));
 memset(phase,0,sizeof(phase));memset(&output,0,sizeof(output));
 memset(good_samples,0,sizeof(good_samples));memset(micro_step,0,sizeof(micro_step));
 memset(micro_power,0,sizeof(micro_power));memset(micro_cross,0,sizeof(micro_cross));
 last_micro=last_body=0;weak_run=micro_streak=0;body_range=-1;
 last_frame=frames=seq=last_motion=drop_at=latch_until=0;
 selected=-1;filled=head=quiet=periodic=have_last=low_count=height_count=height_head=point_count=point_head=0;
 physiological_streak=confirmed_presence=0;
 output.heart10=output.breath10=-1;output.presence=-1;output.fall=-1;
}
int pm_config(const PMConfig *c){
 if(!isfinite(c->height)||!isfinite(c->pitch)||!isfinite(c->yaw)||!isfinite(c->left)||!isfinite(c->right)||!isfinite(c->front)||!isfinite(c->back)||!isfinite(c->bed_height)||!isfinite(c->side))return -1;
#ifdef HRS_SERVER_EMPTY
 const float min_front=c->pitch==-90.f?-8.f:0.f;
#else
 const float min_front=0.f;
#endif
 if(c->height<.3f||c->height>4||c->pitch<-90||c->pitch>45||fabsf(c->yaw)>180||c->left>=c->right||c->back<=c->front||c->front<min_front||c->back>8||c->bed_height<.1f||c->bed_height>1.5f||c->side<.2f||c->side>2)return -1;
 cfg=*c;pm_reset();return 0;
}
static float spectral(const float *x,int n,float hz){
 float coefficient=2*cosf(2*PI*hz/10),a=0,b=0,v;int i;
 for(i=0;i<n;i++){v=x[i]+coefficient*a-b;b=a;a=v;}
 return a*a+b*b-coefficient*a*b;
}
static void biquad(float *x,int n,float cutoff,int high){
 float w=2*PI*cutoff/10,cs=cosf(w),alpha=sinf(w)/1.41421356f,a0=1+alpha;
 float b0=(high?(1+cs):(1-cs))*.5f/a0,b1=(high?-(1+cs):(1-cs))/a0,b2=b0;
 float a1=-2*cs/a0,a2=(1-alpha)/a0,z1=0,z2=0;int i;
 for(i=0;i<n;i++){float y=b0*x[i]+z1;z1=b1*x[i]-a1*y+z2;z2=b2*x[i]-a2*y;x[i]=y;}
}
static int cycle_support(const float *x,float bpm,int heart){
 float lag=600/bpm,sxy=0,sxx=0,syy=0,previous_cross=-1,intervals[100],mean=0,var=0;
 int l=(int)(lag+.5f),i,n=0,good=0;
 for(i=30+l;i<PM_WINDOW-10;i++){sxy+=x[i]*x[i-l];sxx+=x[i]*x[i];syy+=x[i-l]*x[i-l];}
 if(sxy/sqrtf(sxx*syy+1e-20f)<(heart?.4f:.55f))return 0;
 for(i=31;i<PM_WINDOW-10;i++)if(x[i-1]<=0&&x[i]>0){
  float crossing=i-1-x[i-1]/(x[i]-x[i-1]);
  if(previous_cross>=0&&n<100)intervals[n++]=crossing-previous_cross;
  previous_cross=crossing;
 }
 if(n<(heart?8:3))return 0;
 for(i=0;i<n;i++){mean+=intervals[i];if(fabsf(intervals[i]-lag)<.4f*lag)good++;}mean/=n;
 for(i=0;i<n;i++)var+=(intervals[i]-mean)*(intervals[i]-mean);
 return good>=.75f*n&&sqrtf(var/n)/mean<.25f;
}
/* Search only after amplitude/phase continuity checks; no frequency is returned
 * for a constant trace. A spectral peak is still an estimate, not proof of life. */
static float peak(const float *phase_data,int heart,float *confidence){
 static float data[PM_WINDOW],filtered[PM_WINDOW],powers[90],copy[90];float mean=0,slope=0,total=0,recent=0,denominator=0;
 float best=0,best_hz=0,start=heart?.75f:.1f,stop=heart?2.5f:.6f;
 int n=0,i,k;float value;
 for(i=0;i<PM_WINDOW;i++){mean+=phase_data[i];}
 mean/=PM_WINDOW;
 for(i=0;i<PM_WINDOW;i++){float center=i-(PM_WINDOW-1)*.5f;slope+=center*(phase_data[i]-mean);denominator+=center*center;}slope/=denominator;
 for(i=0;i<PM_WINDOW;i++){
  value=phase_data[i]-mean-slope*(i-(PM_WINDOW-1)*.5f);
  if(heart&&i)value=phase_data[i]-phase_data[i-1];
  if(heart&&i==0)value=0;
  total+=value*value;if(i>=PM_WINDOW-30)recent+=value*value;
  filtered[i]=value;
 }
 if(total/PM_WINDOW<.0001f||recent/30<.10f*total/PM_WINDOW){*confidence=0;return 0;}
 biquad(filtered,PM_WINDOW,heart?.7f:.08f,1);biquad(filtered,PM_WINDOW,heart?3:.7f,0);
 for(i=0;i<PM_WINDOW;i++)data[i]=filtered[i]*(.5f-.5f*cosf(2*PI*i/(PM_WINDOW-1)));
 for(k=0;start+k*.025f<=stop+.0001f;k++){
  float hz=start+k*.025f,p=spectral(data,PM_WINDOW,hz);
  powers[n++]=p;if(p>best){best=p;best_hz=hz;}
 }
 for(i=0;i<n;i++)copy[i]=powers[i];
 *confidence=10*log10f((best+1e-12f)/(med(copy,n)+1e-12f));
 /* Cardiac morphology can contain several peaks per beat. Cycle-count support
  * is required for respiration/presence; HR retains spectral/channel checks. */
 return *confidence>=(heart?8:6)&&(heart||cycle_support(filtered,best_hz*60,heart))?best_hz*60:0;
}
static float consensus(float *values,int n,int minimum){
 float best=0;int most=0,i,j,count;float sum;
 for(i=0;i<n;i++){count=0;sum=0;for(j=0;j<n;j++)if(values[j]>0&&fabsf(values[j]-values[i])<=3){count++;sum+=values[j];}
 if(count>most){most=count;best=sum/count;}}
 return most>=minimum?best:0;
}
static void analyse(void){
 static float trace[PM_WINDOW],amplitude[PM_WINDOW];float hr[PM_RX]={0},rr[PM_RX]={0},conf,confidence=0;
 float avg,var,steps;int c,i,j,good,recent_good;
 for(c=0;c<PM_RX;c++){
  avg=var=steps=0;good=recent_good=0;
  for(i=0;i<PM_WINDOW;i++){j=(head+i)%PM_WINDOW;trace[i]=histories[c][j];amplitude[i]=amplitudes[c][j];good+=good_samples[c][j];if(i>=PM_WINDOW-20)recent_good+=good_samples[c][j];if(i>=PM_WINDOW-50)avg+=amplitude[i];if(i&&fabsf(trace[i]-trace[i-1])>2.8f)steps++;}
  avg/=50;
  for(i=PM_WINDOW-50;i<PM_WINDOW;i++)var+=(amplitude[i]-avg)*(amplitude[i]-avg);
  if(good<PM_WINDOW*95/100||recent_good<18||avg<1||sqrtf(var/50)/avg>.7f||steps>=4)continue;
  rr[c]=peak(trace,0,&conf);if(rr[c]>0)confidence+=conf;
  hr[c]=peak(trace,1,&conf);
  if(hr[c]>0&&rr[c]>0)for(i=2;i<=10;i++)if(fabsf(hr[c]-i*rr[c])<3){hr[c]=0;break;}
 }
 {float breath=consensus(rr,PM_RX,2),heart=consensus(hr,PM_RX,2);
  output.breath10=breath>0?(int)(breath*10+.5f):-1;
  output.heart10=heart>0?(int)(heart*10+.5f):-1;
  periodic=breath>0;
  physiological_streak=periodic?physiological_streak+1:0;
  if(physiological_streak>=3)confirmed_presence=1;
  output.quality=(int)clamp(confidence*2,0,100);
 }
 ++seq;
}
static void points_update(const PMPoint *points,int n){
 static float x[64],y[64],z[64],v[64];float base[10],now,prior=0;int m=0,i,j,best=-1,best_n=0;
 float p=cfg.pitch*PI/180,a=cfg.yaw*PI/180;
 /* Stationary targets do not produce CFAR points in every frame. Retain only
  * the range association for 2 s; positive occupancy still needs fresh IQ
  * activity at that range. This never retains a vital-sign value. */
 if(!last_body||frames-last_body>20)body_range=-1;
 for(i=0;i<n&&m<64;i++){
  float forward=cosf(p)*points[i].y-sinf(p)*points[i].z;
  float xx=cosf(a)*points[i].x+sinf(a)*forward;
  float yy=-sinf(a)*points[i].x+cosf(a)*forward;
  float zz=cfg.height+sinf(p)*points[i].y+cosf(p)*points[i].z;
  if(!isfinite(xx)||!isfinite(yy)||!isfinite(zz)||!isfinite(points[i].velocity))continue;
  if(xx<cfg.left-cfg.side||xx>cfg.right+cfg.side||yy<cfg.front||yy>cfg.back||zz<-.25f||zz>2.5f)continue;
  x[m]=xx;y[m]=yy;z[m]=zz;v[m]=fabsf(points[i].velocity);m++;
 }
 /* Require a spatially supported patch; isolated height spikes cannot arm. */
 for(i=0;i<m;i++){int count=0;for(j=0;j<m;j++)if(fabsf(x[j]-x[i])<.4f&&fabsf(y[j]-y[i])<.4f&&fabsf(z[j]-z[i])<.35f)count++;if(count>best_n){best_n=count;best=i;}}
 if(best_n<3){low_count=0;return;}
 {static float zs[64],vs[64],xs[64],ys[64];int count=0;float distance,xx,yy,speed;
  for(j=0;j<m;j++)if(fabsf(x[j]-x[best])<.4f&&fabsf(y[j]-y[best])<.4f&&fabsf(z[j]-z[best])<.35f){zs[count]=z[j];vs[count]=v[j];xs[count]=x[j];ys[count]=y[j];count++;}
  now=med(zs,count);xx=med(xs,count);yy=med(ys,count);speed=med(vs,count);
  distance=sqrtf(xx*xx+yy*yy+(now-cfg.height)*(now-cfg.height));
  if(now>cfg.bed_height+.08f){body_range=distance;last_body=frames;}
  else body_range=-1;
  if(point_count==5){float radial=fabsf(distance-point_ranges[point_head])/.5f;if(radial>.15f&&radial<3&&fabsf(radial-speed)<.5f&&speed>.15f)last_motion=frames;}
  point_ranges[point_head]=distance;point_head=(point_head+1)%5;if(point_count<5)point_count++;
  if(height_count>=10){for(i=0;i<10;i++)base[i]=heights[i];prior=med(base,10);}
  if(cfg.revision&&height_count>=10&&prior-now>.45f&&prior>.65f&&med(vs,count)>.35f)drop_at=frames;
  if(cfg.revision&&drop_at&&frames-drop_at<=50&&now<cfg.bed_height+.15f&&(med(xs,count)<cfg.left||med(xs,count)>cfg.right))low_count++;else low_count=0;
  if(low_count>=20){latch_until=frames+100;drop_at=0;}
  heights[height_head]=now;height_head=(height_head+1)%10;if(height_count<10)height_count++;
 }
}
PMResult pm_step(uint32_t frame,const int16_t *iq,int antennas,const PMPoint *points,int n,float range_step){
 int r,c,best=-1,weak=0,supported;float score,best_score=0,best_power=0;static float magnitudes[PM_BINS];
 if(have_last&&frame-last_frame!=1){pm_reset();}
 have_last=1;last_frame=frame;frames++;
 output.frame=frame;output.revision=cfg.revision;
 if(antennas<PM_RX||range_step<=0){output.presence=-1;output.heart10=output.breath10=-1;return output;}
 /* Per-frame robust noise floor across ranges. No empty-room sample required. */
 for(c=0;c<PM_RX;c++){
  for(r=2;r<PM_BINS;r++){int k=2*(r*antennas+c);magnitudes[r-2]=sqrtf((float)iq[k]*iq[k]+(float)iq[k+1]*iq[k+1]);}
  noise_floor[c]=med(magnitudes,PM_BINS-2);
 }
 for(r=0;r<PM_BINS;r++)if(r*range_step>=.4f&&r*range_step<=3.5f){
  score=0;supported=0;
  for(c=0;c<PM_RX;c++){
   int index=2*(r*antennas+c);float angle=atan2f(iq[index],iq[index+1]),step=wrap(angle-previous[r][c]);
   previous[r][c]=angle;if(frames==1)step=0;
   {float amp=sqrtf((float)iq[index]*iq[index]+(float)iq[index+1]*iq[index+1]);
    if(amp>2.5f*noise_floor[c]+20)supported++;
    energy[r][c]=.97f*energy[r][c]+.03f*(amp>2.5f*noise_floor[c]+20&&fabsf(step)<2.8f?step*step:0);
    /* Short-time coherent motion is occupancy evidence, independent of whether
     * a regular respiratory cycle is measurable. Strong static clutter alone
     * cannot satisfy the phase-energy and cross-receiver requirements. */
    micro_step[r][c]=.75f*micro_step[r][c]+.25f*(amp>2.5f*noise_floor[c]+20&&fabsf(step)<2.8f?step:0);
    micro_power[r][c]=.95f*micro_power[r][c]+.05f*micro_step[r][c]*micro_step[r][c];
   }
   score+=energy[r][c];
  }
  {int d,k=0;for(c=0;c<PM_RX;c++)for(d=0;d<c;d++){
   micro_cross[r][k]=.95f*micro_cross[r][k]+.05f*micro_step[r][c]*micro_step[r][d];k++;
  }}
  if(supported>=2&&score>best_score){best_score=score;best=r;}
 }
 if(selected<0&&best>=0){selected=best;filled=0;}
 /* Retain a path through low motion; only switch after a large sustained score. */
 if(frames%50==0&&best>=0&&selected>=0&&abs(best-selected)>1){for(c=0;c<PM_RX;c++)best_power+=energy[selected][c];if(best_score>3*best_power){selected=best;filled=head=0;memset(phase,0,sizeof(phase));output.heart10=output.breath10=-1;periodic=0;}}
 if(selected>=0){
  for(c=0;c<PM_RX;c++){int k=2*(selected*antennas+c);if(sqrtf((float)iq[k]*iq[k]+(float)iq[k+1]*iq[k+1])<=2.5f*noise_floor[c]+20)weak++;}
  weak_run=weak>2?weak_run+1:0;
  /* Keep actual samples through a <=200 ms fade; analysis still requires
   * >=95% strong samples per receiver. Longer fades invalidate the window. */
  if(weak_run>2){filled=head=0;periodic=0;output.heart10=output.breath10=-1;}
  else {
  for(c=0;c<PM_RX;c++){int k=2*(selected*antennas+c);float angle=atan2f(iq[k],iq[k+1]);float old=filled?histories[c][(head+PM_WINDOW-1)%PM_WINDOW]:angle;
   phase[c]=filled?old+wrap(angle-wrap(old)):angle;
   histories[c][head]=phase[c];amplitudes[c][head]=sqrtf((float)iq[k]*iq[k]+(float)iq[k+1]*iq[k+1]);
   good_samples[c][head]=amplitudes[c][head]>2.5f*noise_floor[c]+20;
  }
  head=(head+1)%PM_WINDOW;if(filled<PM_WINDOW)filled++;
  if(filled==PM_WINDOW&&frames%10==0)analyse();
  }
  output.range_mm=(int)(1000*range_step*selected+.5f);
 }
 points_update(points,n);
 {int active=0,d,k;
  if(frames>=100&&body_range>0)for(r=0;r<PM_BINS;r++)if(fabsf(r*range_step-body_range)<2.5f*range_step){
   k=0;for(c=0;c<PM_RX;c++)for(d=0;d<c;d++){
    float a=micro_power[r][c],b=micro_power[r][d];
    if(a>1.6e-5f&&b>1.6e-5f&&micro_cross[r][k]>.65f*sqrtf(a*b))active=1;
    k++;
   }
  }
  micro_streak=active?micro_streak+1:0;if(micro_streak>=5)last_micro=frames;
 }
 /* At cold start, 40 s of valid reception plus 10 s without supported human
  * evidence means no person detected. After positive physiology, loss of that
  * signal stays uncertain rather than asserting that the bed is empty. */
 if(!periodic&&(!last_motion||frames-last_motion>30)&&(!last_micro||frames-last_micro>20))quiet++;else quiet=0;
 if(periodic||(last_motion&&frames-last_motion<20)||(last_micro&&frames-last_micro<20))output.presence=1;
 else output.presence=frames>=400&&quiet>=100&&!confirmed_presence?0:-1;
 if(output.presence!=1)output.heart10=output.breath10=-1;
 output.fall=!cfg.revision?-1:(frames<latch_until?1:0);output.vital_seq=seq;
 return output;
}
int pm_selftest(void){
 static int16_t iq[PM_BINS*PM_RX*2];PMResult value;int i,r,c;float t,phi;
 PMConfig saved=cfg;int ok;
 pm_reset();memset(iq,0,sizeof(iq));
 for(i=1;i<=600;i++){t=i*.1f;phi=.7f*sinf(2*PI*.2f*t)+.15f*sinf(2*PI*1.125f*t);
  for(r=0;r<PM_BINS;r++)for(c=0;c<PM_RX;c++){int k=2*(r*PM_RX+c);iq[k]=(int16_t)((r==15?3000:100)*sinf(r==15?phi:0));iq[k+1]=(int16_t)((r==15?3000:100)*cosf(r==15?phi:0));}
  value=pm_step(i,iq,PM_RX,0,0,.093840145f);
 }
 ok=value.presence==1&&value.breath10>=105&&value.breath10<=135&&value.heart10>=660&&value.heart10<=690;
 pm_reset();memset(iq,0,sizeof(iq));for(r=0;r<PM_BINS;r++)for(c=0;c<PM_RX;c++)iq[2*(r*PM_RX+c)+1]=100;
 for(i=1;i<=600;i++)value=pm_step(i,iq,PM_RX,0,0,.093840145f);
 ok=ok&&value.presence==0&&value.heart10<0&&value.breath10<0;
 cfg=saved;pm_reset();return ok?0:-1;
}
