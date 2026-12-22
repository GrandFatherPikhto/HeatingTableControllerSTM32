#include <stdarg.h>
static void control_test_send(const char *format, ...)
{
    char body[180]; va_list args; va_start(args,format);
    vsnprintf(body,sizeof body,format,args); va_end(args);
    test_send_command(body,false);
}
static void test_control_protocol(void)
{
    void *flash=mmap((void *)0x0800F000,4096,PROT_READ|PROT_WRITE,
        MAP_PRIVATE|MAP_ANONYMOUS|MAP_FIXED_NOREPLACE,-1,0);
    assert(flash!=MAP_FAILED); memset(flash,0xFF,4096);
    reboot_settings(); lcd_ok=true; fault=NO_FAULT;
    control_test_send("HT1 INFO 200");
    assert(strstr(captured,"HT1 CAPS 200 5 5 50 250 300 2 24 86 12") == captured);
    control_test_send("HT1 CBEGIN 201 77 5 1 %u",control.revision);
    assert(!strcmp(captured,"HT1 OK 201"));
    control_test_send("HT1 CSET 202 77 1 0 80 0 2 0 0 100 0 2 1 0");
    control_test_send("HT1 CMODEL 203 77 1 1 12345 402300 379737 1162525 312127 10000 2869865 1000000 300150 200 1000");
    control_test_send("HT1 CMODEL 204 77 2 0 0 0 0 0 0 0 0 0 0 0 0");
    control_test_send("HT1 CPROG 205 77 1 Photo80 1 5 6 17 123 5");
    assert(!strcmp(captured,"HT1 OK 205"));
    control_test_send("HT1 CCHECK 206 77");
    assert(!strcmp(captured,"HT1 ERR 206 INCOMPLETE"));
    for (unsigned i=1;i<=6;++i) {
        control_test_send("HT1 CSTEP 207 77 1 %u 80 %u 100 %u %u %u",i,i==6?0:1,i==1?40:20,i==1?10:20,i==1?120:150);
        assert(!strcmp(captured,"HT1 OK 207"));
    }
    uint32_t hash=configuration_fingerprint(&control.draft);
    control_test_send("HT1 CAPPLY 208 77 %u",hash^1U);
    assert(!strcmp(captured,"HT1 ERR 208 HASH"));
    control_test_send("HT1 CAPPLY 208 77 %u",hash);
    assert(!strcmp(captured,"HT1 OK 208") && control.ram && !running);
    control_test_send("HT1 SELECT 209 1 %u %u",control.revision,control.hash);
    control_test_send("HT1 CSAVE 210 %u %u",control.revision,control.hash);
    assert(!control.ram && control.saved_hash==hash);
    reboot_settings(); assert(program_bank.items[0].step_count==6 && program_bank.steps[0].trip_c==120 && program_bank.steps[1].trip_c==150);
    assert(program_bank.steps[0].ramp_cutoff_delta_c==40 && program_bank.steps[0].approach_power_pct==10);
    assert(program_bank.steps[1].ramp_cutoff_delta_c==20);
    assert(program_bank.items[0].pwm_period_s==5);
    assert(program_bank.items[0].tuning.value[T_HEATER_TIME]==17);
    assert(program_bank.items[0].tuning.value[T_INTEGRAL_TIME]==123);
    assert(program_bank.items[0].tuning.value[T_COAST_QUARTERS]==5);
    assert(program_bank.steps[0].minutes==1 && program_bank.steps[5].minutes==0);
    control_test_send("HT1 ARM 211 %u %u",control.revision,control.hash);
    unsigned token=control.armed_token;
    assert(token);
    control_test_send("HT1 START 212 %u 1 0 0",token);
    assert(running && control.run_sequence==1);
    control_test_send("HT1 START 212 %u 1 0 0",token);
    assert(running && control.run_sequence==1); /* Replay never restarts. */
    /* Read back a non-default period and exercise the actual selected stage.
     * 10% in a five-second window is 500 ms on and 4500 ms off. */
    temperature[0]=40*4;
    regulate();
    assert(!energized[0] && model_states[0].power_permille==100);
    test_clock_ms+=4499; regulate(); assert(!energized[0]);
    test_clock_ms++; regulate(); assert(energized[0]);
    test_clock_ms+=499; regulate(); assert(energized[0]);
    test_clock_ms++; regulate(); assert(!energized[0]);
    program_tick(test_clock_ms);
    assert(program_hold_ms==0);
    temperature[0]=80*4;
    program_tick(test_clock_ms+=250);
    for (unsigned i=0;i<120;++i) program_tick(test_clock_ms+=250);
    assert(program_hold_ms==30000 && program_stage==0);
    temperature[0]=76*4;
    for (unsigned i=0;i<20;++i) program_tick(test_clock_ms+=250);
    assert(program_hold_ms==30000);
    temperature[0]=80*4;
    program_tick(test_clock_ms+=250);
    for (unsigned i=0;i<119;++i) program_tick(test_clock_ms+=250);
    assert(program_hold_ms==59750 && program_stage==0);
    program_tick(test_clock_ms+=250);
    assert(program_stage==1 && program_hold_ms==0 && running);
    temperature[0]=120*4;
    assert(temperature_fault(0)==NO_FAULT);
    temperature[0]=150*4;
    assert(temperature_fault(0)==OVERHEAT);
    temperature[0]=80*4;
    /* Advance the remaining finite stages, then verify indefinite hold. */
    for (unsigned stage=1;stage<5;++stage) {
        program_tick(test_clock_ms+=250);
        for (unsigned i=0;i<240;++i) program_tick(test_clock_ms+=250);
        assert(program_stage==stage+1 && running);
    }
    program_tick(test_clock_ms+=250);
    for (unsigned i=0;i<480;++i) program_tick(test_clock_ms+=250);
    assert(program_stage==5 && running && program_hold_ms==120000);

    control_test_send("HT1 CBEGIN 213 78 5 0 %u",control.revision);
    assert(!strcmp(captured,"HT1 ERR 213 BUSY"));
    control_test_send("HT1 STOP 214");
    assert(!running && !energized[0] && !energized[1]);
    control_test_send("HT1 START 212 %u 1 0 0",token); assert(!running);
    control_test_send("HT1 ARM 215 %u %u",control.revision,control.hash);
    control_test_send("HT1 START 216 %u 2 1 1000",control.armed_token);
    assert(running); control_tick(HAL_GetTick()+1001);
    assert(!running && control.stop_reason==STOP_LINK && fault==NO_FAULT);
    fault=OVERHEAT; lcd_ok=false;
    control_test_send("HT1 STOP 217"); assert(!running && fault==OVERHEAT);
    fault=NO_FAULT; lcd_ok=true;
    /* Big header is rejected before writing beyond the shared pool. */
    control_test_send("HT1 CBEGIN 218 79 5 24 %u",control.revision);
    control_test_send("HT1 CPROG 219 79 1 Big 1 2 86 15 300 8");
    assert(!strcmp(captured,"HT1 ERR 219 MEMORY"));
    assert(munmap(flash,4096)==0);
}
