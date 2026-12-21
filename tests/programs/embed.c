/* Guest side of tests/embed_api.py: drives the embedding API's host through PANDA hypercalls
 * (MAGIC_AGENT; the host registers it with panda_register_guest_hypercall). Each phase is one or
 * more hypercalls; the host checks what it sees and answers in the return register. */
#include "sys.h"

#define OP_HELLO 1      /* a = buf, b = len, c = REGVAL: host reads buf, checks c's register, writes */
#define OP_ECHO 2       /* a = sum of the bytes the host wrote at buf + 64 */
#define OP_LOOP 3       /* a = i: host answers i + 1 */
#define OP_LOOPDONE 4   /* a = wrong answers seen */
#define OP_SAVE 5       /* host schedules a snapshot save */
#define OP_SAVED 6      /* host answers 1 once the save is done */
#define OP_AFTER 7      /* a = counter after the save: host schedules a load the first time */
#define OP_WAIT 8       /* host answers 1 once the load is done */
#define OP_EVENT 9      /* host emits a QMP event */
#define OP_EVSEEN 10    /* host answers 1 once its QMP client saw the event (2: gave up) */
#define OP_END 11       /* host ends the run */

#define REGVAL 0x1234567890abcdeful
#define HELLO "embedding API, guest memory"

static char buf[128];
static volatile long counter;

void _start_c(void *sp)
{
    (void)sp;
    hc_setup();
    for (unsigned i = 0; i < sizeof HELLO; i++)
        buf[i] = HELLO[i];
    long ok = hc(OP_HELLO, (long)buf, sizeof HELLO, (long)REGVAL);
    long sum = 0;
    for (int i = 0; i < 16; i++)
        sum += (unsigned char)((volatile char *)buf)[64 + i];
    hc(OP_ECHO, sum, ok, 0);

    long n = hc(OP_LOOP, -1, 0, 0), bad = 0;
    for (long i = 0; i < n; i++)
        if (hc(OP_LOOP, i, 0, 0) != i + 1)
            bad++;
    hc(OP_LOOPDONE, bad, 0, 0);

    hc(OP_SAVE, 0, 0, 0);
    while (hc(OP_SAVED, 0, 0, 0) == 0)
        ;
    counter++;
    hc(OP_AFTER, counter, 0, 0);
    while (hc(OP_WAIT, 0, 0, 0) == 0)
        ;

    hc(OP_EVENT, 0, 0, 0);
    while (hc(OP_EVSEEN, 0, 0, 0) == 0)
        ;
    for (;;)
        hc(OP_END, 0, 0, 0);
}
