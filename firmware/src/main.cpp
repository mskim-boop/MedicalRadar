#include <Arduino.h>
#include "driver/uart.h"
#include "patient_core.h"
#include "sensor_profile.h"
#ifdef HRS_REPLAY_ONLY
#include "replay_bed_support.h"
#endif
#ifdef HRS_HYBRID
#include "hybrid_storage.h"
static HybridStorage installation;
#elif defined(HRS_SERVER_EMPTY)
#include "server_empty.h"
static ServerEmpty bedFall;
#else
#include "bed_fall_storage.h"
static BedFallStorage bedFall;
#endif
static QueueHandle_t q1,q2;
static uint32_t bridgeSeq=0,frameCount=0,badFrames=0,overflows=0;
static bool productMode=true,maintenance=false,hostOwned=false,autoWaiting=false,measuring=false;
static char commandLine[256],automaticReply[1024];static size_t commandLength=0,replyLength=0;
static uint8_t pending[24576];static size_t pendingLength=0;
/* Raw frames use a bounded queue and spare TX capacity only. Measurements keep
 * priority; saturation drops complete raw frames and is reported explicitly. */
static uint8_t *rawFrames[2]={nullptr,nullptr};static uint32_t rawLengths[2],rawIds[2],rawCrcs[2];
static size_t rawCapacity[2]={};
static unsigned rawHead=0,rawCount=0,rawOffset=0;static bool rawEnabled=false;
#ifdef HRS_HYBRID
static bool rawForInstallation=false;
#ifdef HRS_REPLAY_ONLY
static bool replayRoute=false;
#endif
#endif
static uint32_t rawSent=0,rawDropped=0;
#ifdef HRS_HYBRID
static SemaphoreHandle_t rawMutex,txMutex;
struct MutexGuard {
 SemaphoreHandle_t handle;
 explicit MutexGuard(SemaphoreHandle_t h):handle(h){xSemaphoreTake(handle,portMAX_DELAY);}
 ~MutexGuard(){xSemaphoreGive(handle);}
};
#define RAW_LOCK MutexGuard rawGuard(rawMutex)
#else
#define RAW_LOCK (void)0
#endif
static void clearRawUnlocked(){rawDropped+=rawCount;rawHead=rawCount=rawOffset=0;}
static void clearRaw(){RAW_LOCK;clearRawUnlocked();}
static bool enableRaw(){
 RAW_LOCK;
 #ifdef HRS_HYBRID
 constexpr size_t initial=8192; // 6,144-byte IQ plus typical point TLVs
 #else
 constexpr size_t initial=24576;
 #endif
 for(unsigned i=0;i<2;++i)if(!rawFrames[i]){
  rawFrames[i]=(uint8_t *)malloc(initial);
  rawCapacity[i]=rawFrames[i]?initial:0;
 }
 if(rawFrames[0]&&rawFrames[1])return true;
 for(auto &buffer:rawFrames){free(buffer);buffer=nullptr;}
 return false;
}
static void disableRaw(){
 RAW_LOCK;rawEnabled=false;clearRawUnlocked();
 for(auto &buffer:rawFrames){free(buffer);buffer=nullptr;}
}
#ifdef HRS_HYBRID
static void resetProcessing(){hybrid_break();}
#else
static void resetProcessing(){pm_reset();bedFall.breakStream();}
#endif
static uint32_t bootTime=0,automaticDeadline=0;static int automaticIndex=0;
static void emit(uint8_t channel,const uint8_t *data,uint16_t n){
 #ifdef HRS_HYBRID
 MutexGuard txGuard(txMutex);
 #endif
 uint8_t h[11]={'R','8','B','R',channel,(uint8_t)n,(uint8_t)(n>>8),(uint8_t)bridgeSeq,(uint8_t)(bridgeSeq>>8),(uint8_t)(bridgeSeq>>16),(uint8_t)(bridgeSeq>>24)};
 bridgeSeq++;Serial.write(h,sizeof(h));if(n)Serial.write(data,n);
}
static void note(const char *s){emit(0,(const uint8_t *)s,strlen(s));}
static void reply(const char *cmd,bool ok,const char *detail=""){
 char b[512];int n=snprintf(b,sizeof(b),"%s\r\n%s\n%s\nmmwDemo:/>\n",cmd,detail,ok?"Done":"Error -1");emit(1,(const uint8_t *)b,n);
}
static uint32_t crc32(const uint8_t *p,size_t n){uint32_t crc=0xffffffff;while(n--){crc^=*p++;for(int i=0;i<8;i++)crc=(crc>>1)^((crc&1)?0xedb88320:0);}return ~crc;}
static void enqueueRaw(const uint8_t *data,size_t total,uint32_t frame){
 RAW_LOCK;
 if(!rawEnabled)return;
 if(rawCount==2){rawDropped++;return;}
 unsigned slot=(rawHead+rawCount)%2;
 if(total>rawCapacity[slot]){
  const size_t capacity=std::max(total,size_t(8192));
  uint8_t *larger=(uint8_t *)realloc(rawFrames[slot],capacity);
  if(!larger){rawDropped++;return;}
  rawFrames[slot]=larger;rawCapacity[slot]=capacity;
 }
 memcpy(rawFrames[slot],data,total);
 rawLengths[slot]=total;rawIds[slot]=frame;rawCrcs[slot]=crc32(data,total);rawCount++;
}
static void pumpRaw(){
 RAW_LOCK;
 if(!rawCount)return;
 size_t n=min((size_t)512,(size_t)(rawLengths[rawHead]-rawOffset));
 if(Serial.availableForWrite()<(int)(11+20+n+256))return;
 uint8_t chunk[532];memcpy(chunk,"RAW1",4);memcpy(chunk+4,&rawIds[rawHead],4);
 memcpy(chunk+8,&rawLengths[rawHead],4);memcpy(chunk+12,&rawOffset,4);memcpy(chunk+16,&rawCrcs[rawHead],4);
 memcpy(chunk+20,rawFrames[rawHead]+rawOffset,n);emit(3,chunk,n+20);rawOffset+=n;
 if(rawOffset==rawLengths[rawHead]){rawOffset=0;rawHead=(rawHead+1)%2;rawCount--;rawSent++;}
}
#ifdef HRS_HYBRID
// USB TX runs while the sensor task beamforms a five-frame block on the other core.
static void rawTransmitter(void *) {
 for(;;){
  for(int i=0;i<6;++i) pumpRaw();
  vTaskDelay(1);
 }
}
#endif
static void resetRadar(bool flashing){
 measuring=false;pendingLength=0;clearRaw();resetProcessing();
 digitalWrite(21,LOW);digitalWrite(32,LOW);digitalWrite(5,LOW);
 pinMode(21,OUTPUT);pinMode(32,OUTPUT);pinMode(5,OUTPUT);
 if(flashing)digitalWrite(5,HIGH);
 delay(30);digitalWrite(32,HIGH);delay(30);digitalWrite(21,HIGH);delay(30);
 bootTime=millis();automaticIndex=0;autoWaiting=false;replyLength=0;
 note(flashing?"FLASH_MODE_CANDIDATE":"VENDOR_RUN_RESET");
}
static bool initUart(uart_port_t port,int baud,int tx,int rx,QueueHandle_t *q){
 uart_config_t c={};c.baud_rate=baud;c.data_bits=UART_DATA_8_BITS;c.parity=UART_PARITY_DISABLE;c.stop_bits=UART_STOP_BITS_1;c.flow_ctrl=UART_HW_FLOWCTRL_DISABLE;c.source_clk=UART_SCLK_APB;
 #ifdef HRS_HYBRID
 const int rxBytes=port==UART_NUM_1 ? 2048 : 32768;
 #else
 const int rxBytes=32768;
 #endif
 return uart_param_config(port,&c)==ESP_OK&&uart_set_pin(port,tx,rx,UART_PIN_NO_CHANGE,UART_PIN_NO_CHANGE)==ESP_OK&&uart_driver_install(port,rxBytes,0,32,q,0)==ESP_OK;
}
static uint32_t u32(const uint8_t *p){uint32_t v;memcpy(&v,p,4);return v;}
static void processFrame(const uint8_t *data,size_t total){
 uint32_t count=u32(data+28),tlvs=u32(data+32);const PMPoint *points=nullptr;const int16_t *iq=nullptr;size_t pos=40;
 if(count>512||tlvs>16){badFrames++;resetProcessing();return;}
 for(uint32_t i=0;i<tlvs;i++){
  if(pos+8>total){badFrames++;resetProcessing();return;}
  uint32_t type=u32(data+pos),length=u32(data+pos+4);pos+=8;
  if(pos+length>total){badFrames++;resetProcessing();return;}
  if(type==1){if(length!=count*16){badFrames++;resetProcessing();return;}points=(const PMPoint *)(data+pos);}
  if(type==8){if(length!=128*12*4){badFrames++;resetProcessing();return;}iq=(const int16_t *)(data+pos);}
  pos+=length;
 }
 if(!iq||(count&&!points)){badFrames++;resetProcessing();return;}
 const uint32_t begin=micros(),frame=u32(data+20);
#ifdef HRS_HYBRID
 const auto state=hybrid_step(frame,iq,points,count);
 #ifdef HRS_REPLAY_ONLY
 const bool routed=replayRoute;
 #else
 const bool routed=true;
 #endif
 const int presence=routed && state.alarm==1 ? 0 : state.presence;
 if (rawEnabled && !rawForInstallation && presence!=1) {
     RAW_LOCK;
     clearRawUnlocked();
 }
 #ifndef HRS_REPLAY_ONLY
 installation.capture(frame);
 #endif
 char line[256];
 int n=snprintf(line,sizeof(line),"HB1,%lu,%d,%d,%d,%lu,%lu,%lu",(unsigned long)frame,
     presence,state.alarm,state.event,(unsigned long)state.motion_frame,
     (unsigned long)state.hold_frames,(unsigned long)(micros()-begin));
#else
#ifdef HRS_SERVER_EMPTY
 PMResult p=bedFall.measure(frame,iq,points,count);
 char line[128];int n=snprintf(line,sizeof(line),"BM1,%lu,%d,%d,%d,%d",
     (unsigned long)frame,p.heart10,p.breath10,p.presence,p.fall);
#else
 PMResult p=pm_step(frame,iq,12,points,count,.09384014489f);
 p.fall=bedFall.update(frame,iq,points,count);
 const uint32_t duration=micros()-begin;
 char line[256];int n=snprintf(line,sizeof(line),"PM1,%lu,%lu,%lu,%d,%d,%d,%d,%d,%d,%lu,%lu,262145",(unsigned long)p.frame,(unsigned long)millis(),(unsigned long)p.vital_seq,p.heart10,p.breath10,p.presence,p.fall,p.quality,p.range_mm,(unsigned long)p.revision,(unsigned long)duration);
#endif
#endif
 if(n>0&&n<220){uint32_t crc=crc32((uint8_t *)line,n);n+=snprintf(line+n,sizeof(line)-n,"*%08lx\n",(unsigned long)crc);emit(2,(const uint8_t *)line,n);}
 #ifdef HRS_HYBRID
 // Emit the state first. The raw transmitter can only acquire this packet after HB1.
 if (rawForInstallation || presence==1) enqueueRaw(data,total,frame);
 #else
 enqueueRaw(data,total,frame);
 #endif
 frameCount++;measuring=true;
}
static void processData(const uint8_t *data,size_t n){
 static const uint8_t magic[8]={2,1,4,3,6,5,8,7};
 if(n+pendingLength>sizeof(pending)){pendingLength=0;badFrames++;resetProcessing();}
 memcpy(pending+pendingLength,data,n);pendingLength+=n;
 while(pendingLength>=40){
  size_t start=0;while(start+8<=pendingLength&&memcmp(pending+start,magic,8))start++;
  if(start){memmove(pending,pending+start,pendingLength-start);pendingLength-=start;}
  if(pendingLength<40)return;
  uint32_t length=u32(pending+12);
  if(length<40||length>sizeof(pending)){memmove(pending,pending+1,--pendingLength);badFrames++;resetProcessing();continue;}
  if(pendingLength<length)return;
  processFrame(pending,length);memmove(pending,pending+length,pendingLength-length);pendingLength-=length;
 }
}
static void pump(uart_port_t port,uint8_t channel,QueueHandle_t q){
 uart_event_t event;
 while(xQueueReceive(q,&event,0)==pdTRUE){
  if(event.type==UART_FIFO_OVF||event.type==UART_BUFFER_FULL){overflows++;pendingLength=0;resetProcessing();note(channel==1?"CLI_OVERFLOW":"DATA_OVERFLOW");}
  if(event.type==UART_FRAME_ERR||event.type==UART_PARITY_ERR)note(channel==1?"CLI_FRAMING_ERROR":"DATA_FRAMING_ERROR");
 }
 uint8_t b[1024];int n;
 while((n=uart_read_bytes(port,b,sizeof(b),0))>0){
  if(channel==1){
   emit(1,b,n);
   if(!hostOwned&&automaticIndex<SENSOR_PROFILE_COUNT){
    size_t copy=min((size_t)n,sizeof(automaticReply)-1-replyLength);memcpy(automaticReply+replyLength,b,copy);replyLength+=copy;automaticReply[replyLength]=0;
    if(autoWaiting&&strstr(automaticReply,"Done")){autoWaiting=false;automaticIndex++;replyLength=0;}
   }
  }else if(productMode&&!maintenance)processData(b,n);else emit(2,b,n);
 }
}
static void automaticConfiguration(){
 if(hostOwned||maintenance||!productMode||millis()-bootTime<2500||automaticIndex>=SENSOR_PROFILE_COUNT)return;
 if(autoWaiting){if((int32_t)(millis()-automaticDeadline)>0){hostOwned=true;note("PRODUCT_AUTOSTART_FAILED");}return;}
 const char *line=SENSOR_PROFILE[automaticIndex];uart_write_bytes(UART_NUM_1,line,strlen(line));uart_write_bytes(UART_NUM_1,"\r\n",2);replyLength=0;automaticReply[0]=0;autoWaiting=true;automaticDeadline=millis()+7000;
}
static void handleCommand(char *s){
 if(!strcmp(s,"PING")){note("PONG");return;}
#ifdef HRS_SERVER_EMPTY
 if(!strcmp(s,"C:emptyStatus")){
   char state[128];bedFall.status(state,sizeof(state));reply("emptyStatus",true,state);
 }else if(!strncmp(s,"C:emptyStart ",13)){
   reply(s+2,bedFall.start(s+13));
 }else if(*s){
   reply("unsupported",false,"ONLY_EMPTY_CALIBRATION");
 }
 return;
#else
 if(!strcmp(s,"MODE:BRIDGE")){disableRaw();maintenance=true;productMode=false;hostOwned=true;pendingLength=0;resetProcessing();note("BRIDGE_MODE_READY");return;}
 if(!strcmp(s,"MODE:PRODUCT")){disableRaw();maintenance=false;productMode=true;pendingLength=0;resetProcessing();note("PRODUCT_MODE_READY");return;}
 if(!strcmp(s,"BOOT_FLASH")){maintenance=true;productMode=false;hostOwned=true;resetRadar(true);return;}
 if(!strcmp(s,"RESET_RUN")){maintenance=false;productMode=true;hostOwned=false;resetRadar(false);return;}
 if(!strcmp(s,"BREAK")){uart_wait_tx_done(UART_NUM_1,pdMS_TO_TICKS(100));pinMode(10,OUTPUT);digitalWrite(10,LOW);delay(100);digitalWrite(10,HIGH);uart_set_pin(UART_NUM_1,10,9,UART_PIN_NO_CHANGE,UART_PIN_NO_CHANGE);note("BREAK_SENT");return;}
 if(!strncmp(s,"DATA_BAUD:",10)){int rate=atoi(s+10);if(rate==115200||rate==230400||rate==460800||rate==921600){uart_flush_input(UART_NUM_2);uart_set_baudrate(UART_NUM_2,rate);note("DATA_BAUD_OK");}else note("BAD_BAUD");return;}
 if(!strncmp(s,"H:",2)){
  maintenance=true;productMode=false;hostOwned=true;uint8_t bytes[120];unsigned value;size_t n=0;bool ok=((strlen(s)-2)%2==0);
  for(size_t i=2;ok&&i<strlen(s);i+=2){if(n>=sizeof(bytes)||!isxdigit(s[i])||!isxdigit(s[i+1])||sscanf(s+i,"%2x",&value)!=1)ok=false;else bytes[n++]=(uint8_t)value;}
  if(ok)uart_write_bytes(UART_NUM_1,bytes,n);else note("BAD_HEX");return;
 }
 if(strncmp(s,"C:",2))return;
 s+=2;
#ifdef HRS_HYBRID
 if(!strcmp(s,"hybridStatus")){
  char info[192];
  const char *phases[]={"NEEDS_SITE","WARMUP","LEARNING","READY","RESOURCE_ERROR"};
  snprintf(info,sizeof(info),"HB1 %s bootcal=1 ref=1 rawgate=1 mattress=%u progress=%u err=%u dram=%u heap=%u largest=%u",installation.ready?phases[hybrid_boot_phase()]:"NEEDS_SITE",
           unsigned(installation.ready && installation.mattressReady),hybrid_progress(),hybrid_error(),(unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT),
           (unsigned)ESP.getFreeHeap(),(unsigned)ESP.getMaxAllocHeap());
  reply(s,true,info);return;
 }
 if(!strcmp(s,"hybridRefInfo")){
  char info[160]={};
  bool ok=installation.describe(info,sizeof(info));reply(s,ok,info);return;
 }
 if(!strncmp(s,"hybridRef ",10)){
  char id[33];unsigned long offset;int used=0;
  if(sscanf(s+10,"%32[0-9a-f] %lu%n",id,&offset,&used)!=2 || s[10+used] || strlen(id)!=32) return;
  uint8_t packet[4+32+4+512];
  size_t size=installation.readReference(id,offset,packet+40,512);
  if(size){
   memcpy(packet,"REF1",4);memcpy(packet+4,id,32);memcpy(packet+36,&offset,4);
   emit(3,packet,40+size);
  }
  return;
 }
 if(!strcmp(s,"bedFallAck")){hybrid_ack();reply(s,true);return;}
 if(!strncmp(s,"hybridSiteBegin ",16)){
  unsigned long bytes,crc;int used=0;
  bool ok=sscanf(s+16,"%lu %lx%n",&bytes,&crc,&used)==2 && !s[16+used] && !rawEnabled && installation.start(bytes,crc);
  reply(s,ok);return;
 }
 if(!strncmp(s,"hybridSiteChunk ",16)){
  char *end;unsigned long offset=strtoul(s+16,&end,10);
  reply(s,end>s+16 && *end==' ' && installation.chunk(offset,end+1));return;
 }
 if(!strcmp(s,"hybridSiteCommit")){reply(s,installation.finish());return;}
#else
 if(!strcmp(s,"bedFallAck")){bedFall.acknowledge();reply(s,true);return;}
 if(!strcmp(s,"bedFallStatus")){char detail[240];bedFall.status(detail,sizeof(detail));reply(s,true,detail);return;}
 if(!strncmp(s,"bedFallCfg ",11)){
  HrsBedConfig cfg{};int used=0;
  const int fields=sscanf(s+11,"%lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %n",
      &cfg.x,&cfg.y,&cfg.z,&cfg.yaw,&cfg.pitch,&cfg.roll,&cfg.left,&cfg.right,&cfg.front,&cfg.back,&cfg.margin,&cfg.height,&used);
  const bool ok=fields==12&&s[11+used]==0&&bedFall.configure(cfg);
  reply(s,ok,ok?"BED_FALL_CONFIGURED":"BED_FALL_CONFIG_REJECTED");return;
 }
#endif
#ifdef HRS_HYBRID
 if(!strcmp(s,"rawCapture 2")){
  if(!enableRaw()){reply(s,false,"RAW_BUFFER_ALLOCATION_FAILED");return;}
  {RAW_LOCK;clearRawUnlocked();rawForInstallation=true;rawEnabled=true;}
  reply(s,true,"RAW_CAPTURE_INSTALLATION");return;
 }
#endif
 if(!strcmp(s,"rawCapture 1")||!strcmp(s,"rawCapture 0")){
#ifdef HRS_HYBRID
  if(rawForInstallation) clearRaw();
  rawForInstallation=false;
#endif
  if(s[11]=='1'){
#ifdef HRS_HYBRID
   // Allocate lazily on the first occupied frame so boot learning has the full heap.
   RAW_LOCK;
   rawEnabled=true;
#else
   if(!enableRaw()){reply(s,false,"RAW_BUFFER_ALLOCATION_FAILED");return;}
   rawEnabled=true;
#endif
  }else disableRaw();
  reply(s,true,rawEnabled?"RAW_CAPTURE_ON":"RAW_CAPTURE_OFF");return;
 }
#ifndef HRS_HYBRID
 if(!strncmp(s,"patientMonitorCfg ",18)){
  PMConfig c={};unsigned long revision=0;int used=0;
  int n=sscanf(s+18,"%lu %f %f %f %f %f %f %f %f %f %n",&revision,&c.height,&c.pitch,&c.yaw,&c.left,&c.right,&c.front,&c.back,&c.bed_height,&c.side,&used);c.revision=revision;
  bool ok=n==10&&s[18+used]==0&&pm_config(&c)==0;pendingLength=0;reply(s,ok);return;
 }
 if(!strcmp(s,"patientMonitorTest")){if(measuring){reply(s,false,"Stop sensor before self-test");return;}bool ok=pm_selftest()==0;reply(s,ok,ok?"PATIENT_SELFTEST PASS":"PATIENT_SELFTEST FAIL");return;}
#endif
 if(!strcmp(s,"patientMonitorStatus")){char detail[220];snprintf(detail,sizeof(detail),"PATIENT_STATUS product=%d frames=%lu bad=%lu overflow=%lu raw_enabled=%d raw_sent=%lu raw_dropped=%lu raw_queued=%u",productMode,(unsigned long)frameCount,(unsigned long)badFrames,(unsigned long)overflows,rawEnabled,(unsigned long)rawSent,(unsigned long)rawDropped,rawCount);reply(s,true,detail);return;}
 if(!strcmp(s,"bpmCfg -1 0 0 0")){reply(s,true);return;}
 hostOwned=true;autoWaiting=false;
 if(!strcmp(s,"sensorStop")){measuring=false;pendingLength=0;resetProcessing();}
 uart_write_bytes(UART_NUM_1,s,strlen(s));uart_write_bytes(UART_NUM_1,"\r\n",2);
#endif
}
#ifdef HRS_REPLAY_ONLY
// The test build owns USB only and never opens or configures the real radar.
static void replayCommand(const char *line) {
 if(!strcmp(line,"PING")){note("HRS_REPLAY_ONLY RP1");return;}
 if(!strcmp(line,"RP1 ROUTE")){
  replayRoute=true;
  {RAW_LOCK;rawEnabled=true;}
  note("REPLAY_ROUTE_OK");return;
 }
 if(!strcmp(line,"RP1 BELOW OFF")){hybrid_replay_below(false);note("REPLAY_BELOW_OK");return;}
 if(!strcmp(line,"RP1 BELOW ON")){hybrid_replay_below(true);note("REPLAY_BELOW_OK");return;}
 if(!strcmp(line,"RP1 BOOT_STATUS")){
  char info[96];
  snprintf(info,sizeof(info),"RP1_BOOT phase=%d progress=%u resource=%u",hybrid_boot_phase(),hybrid_progress(),hybrid_error());
  note(info);return;
 }
 if(!strcmp(line,"RP1 MEMORY")){
  char info[128];
  snprintf(info,sizeof(info),"RP1_MEMORY psram=%lu heap=%lu largest=%lu",
           (unsigned long)ESP.getPsramSize(),(unsigned long)ESP.getFreeHeap(),
           (unsigned long)ESP.getMaxAllocHeap());
  note(info);return;
 }
 char kind[8]={};unsigned long length=0,verify=0;int used=0;
 if(sscanf(line,"RP1 %7s %lu %lx%n",kind,&length,&verify,&used)!=3 || line[used]){
  note("REPLAY_BAD_HEADER");return;
 }
 const bool boot=!strcmp(kind,"BOOT");
 const bool site=boot||!strcmp(kind,"SITE");
 const bool frame=!strcmp(kind,"FRAME");
 const bool occ=!strcmp(kind,"OCC");
 if((!site&&!frame&&!occ) || (site&&(length<124||length>112*1024)) ||
    (occ&&(!installation.ready||length<4||length>2048)) ||
    (frame&&(!installation.ready||length<40||length>sizeof(pending)))){
  note("REPLAY_BAD_LENGTH_OR_STATE");return;
 }
 if(site){installation.prepareReplay();replay_bed_clear();hybrid_replay_below(true);}
 std::unique_ptr<uint8_t[]> image(site?new(std::nothrow) uint8_t[length]:nullptr);
 if(site&&!image){note("REPLAY_NO_MEMORY");return;}
 uint8_t *data=site?image.get():pending;
 note("REPLAY_SEND");
 if(Serial.readBytes(data,length)!=length || crc32(data,length)!=verify){
  note("REPLAY_BAD_PAYLOAD");return;
 }
 if(site){note(installation.replaySite(std::move(image),length,boot)?"REPLAY_SITE_OK":"REPLAY_SITE_INVALID");return;}
 if(occ){note(replay_bed_load(data,length)?"REPLAY_OCC_OK":"REPLAY_BAD_OCC");return;}
 static const uint8_t magic[]={2,1,4,3,6,5,8,7};
 if(memcmp(data,magic,sizeof(magic)) || u32(data+12)!=length){note("REPLAY_NOT_TI_PACKET");return;}
 processFrame(data,length);
 note("REPLAY_FRAME_DONE");
}
#endif
void setup(){
 Serial.setRxBufferSize(2048);Serial.setTxBufferSize(4096);Serial.begin(921600);delay(500);
#ifdef HRS_HYBRID
 rawMutex=xSemaphoreCreateMutex();txMutex=xSemaphoreCreateMutex();
 if(!rawMutex||!txMutex) abort();
 #ifdef HRS_REPLAY_ONLY
 Serial.setTimeout(2000);
 if(xTaskCreatePinnedToCore(rawTransmitter,"hrs-raw-tx",3072,nullptr,2,nullptr,0)!=pdPASS) abort();
 note("HRS_REPLAY_ONLY RP1");
 return;
 #else
 installation.begin();
 #endif
#else
 bedFall.begin();
#ifdef HRS_SERVER_EMPTY
 const PMConfig site=bedFall.vitalGeometry();
 if(pm_config(&site)!=0) abort();
#endif
#endif
 bool c=initUart(UART_NUM_1,115200,10,9,&q1),d=initUart(UART_NUM_2,921600,UART_PIN_NO_CHANGE,18,&q2);
#ifdef HRS_HYBRID
 note(c&&d?"HRS_HYBRID_READY HB1 RAW1":"UART_INIT_FAILED");
#elif defined(HRS_SERVER_EMPTY)
 note(c&&d?"HRS_PM_SERVER_EMPTY_PREVIEW_1":"UART_INIT_FAILED");
#else
 note(c&&d?"PATIENT_PRODUCT_READY v0.4.0-rc.5 RAW1 BED_FALL":"UART_INIT_FAILED");
#endif
 if(!c||!d)while(true)delay(1000);
 resetRadar(false);
#ifdef HRS_HYBRID
 if(xTaskCreatePinnedToCore(rawTransmitter,"hrs-raw-tx",3072,nullptr,2,nullptr,0)!=pdPASS) abort();
#endif
}
void loop(){
 while(Serial.available()){
  char c=Serial.read();if(c=='\r')continue;
  if(c=='\n'){commandLine[commandLength]=0;
 #ifdef HRS_REPLAY_ONLY
 replayCommand(commandLine);
 #else
 handleCommand(commandLine);
 #endif
 commandLength=0;}
  else if(commandLength<sizeof(commandLine)-1)commandLine[commandLength++]=c;
  else{commandLength=0;note("COMMAND_TOO_LONG");}
 }
 #ifndef HRS_REPLAY_ONLY
 pump(UART_NUM_1,1,q1);pump(UART_NUM_2,2,q2);automaticConfiguration();
 #endif
 #ifndef HRS_HYBRID
 pumpRaw();
 #endif
 delay(1);
}
