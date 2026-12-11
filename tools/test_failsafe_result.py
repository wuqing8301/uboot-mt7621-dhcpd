#!/usr/bin/env python3
"""Host regression tests of the actual upload/result C handlers.

Extract the production functions verbatim and supply Flash/network test doubles.
This tests handler state transitions, not the TCP stack or real Flash hardware.
"""
from pathlib import Path
import re
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def function(source, name):
    start = source.index('static void ' + name + '(')
    brace = source.index('{', start)
    depth = 1
    pos = brace + 1
    while depth:
        depth += (source[pos] == '{') - (source[pos] == '}')
        pos += 1
    return source[start:pos]


def main():
    source = (ROOT/'failsafe/failsafe.c').read_text()
    globals_ = source[source.index('static u32 upload_data_id;'):
                      source.index('static void not_found_handler(')]
    fw_enum = re.search(r'enum failsafe_fw_type \{.*?\};', source, re.S).group()
    code = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
#define IS_ENABLED(x) 0
#define NETLOOP_SUCCESS 1
#include "HTTPD_HEADER"
typedef struct { char bytes[64]; } image_header_t;
static int fdt_check_header(const void *p) { return -1; }
static int image_check_magic(const image_header_t *p) { return 1; }
static void md5(u8 *p, size_t len, u8 out[16]) { memset(out, 0, 16); }
u32 upload_id = 1;
static int writes, write_result, net_completions, kind, allocation_fail;
static void net_set_state(int state) { assert(state == NETLOOP_SUCCESS); net_completions++; }
static int mock_write(size_t addr, uint32_t size, int which) {
    assert(addr && size == 64); writes++; kind = which; return write_result;
}
static int write_firmware_failsafe(size_t a, uint32_t n) { return mock_write(a,n,1); }
static int write_uboot_failsafe(size_t a, uint32_t n) { return mock_write(a,n,2); }
static int write_factory_failsafe(size_t a, uint32_t n) { return mock_write(a,n,3); }
struct httpd_form_value *httpd_request_find_value(struct httpd_request *r, const char *name) {
    unsigned i;
    for (i=0; i<r->form.count; i++)
        if (!strcmp(r->form.values[i].name,name)) return &r->form.values[i];
    return NULL;
}
static void *mock_calloc(size_t n, size_t size) {
    return allocation_fail ? NULL : calloc(n,size);
}
#define calloc mock_calloc
GLOBALS
FW_ENUM
static enum failsafe_fw_type fw_type;
UPLOAD_HANDLER
RESULT_HANDLER
static struct httpd_request request;
static char payload[64];
static void fresh(void) {
    reset_upload_state(); writes=0; write_result=0; net_completions=0;
    allocation_fail=0; kind=0; memset(&request,0,sizeof(request));
}
static void upload(const char *name, size_t length) {
    struct httpd_response resp = {0};
    upload_id++;
    request.form.count=1;
    request.form.values[0].name=name;
    request.form.values[0].data=payload;
    request.form.values[0].size=length;
    upload_handler(HTTP_CB_NEW,&request,&resp);
}
static void query(struct httpd_response *resp, const char *expected) {
    memset(resp,0,sizeof(*resp));
    result_handler(HTTP_CB_NEW,&request,resp);
    assert(!strcmp(resp->data,expected));
}
static void close_result(struct httpd_response *resp) {
    result_handler(HTTP_CB_CLOSED,&request,resp);
    assert(!resp->session_data);
}
int main(void) {
    struct httpd_response a,b;
    fresh(); query(&a,"failed"); close_result(&a);
    assert(writes==0 && net_completions==0);

    fresh(); upload("firmware",64);
    query(&a,"success"); query(&b,"success");
    assert(writes==1 && kind==1 && upgrade_success);
    close_result(&b); close_result(&a);
    assert(net_completions==2);
    close_result(&a); /* duplicate cleanup is harmless */
    assert(net_completions==2);

    fresh(); upload("firmware",64); write_result=-1;
    query(&a,"failed"); query(&b,"failed");
    assert(writes==1 && !upgrade_success);
    close_result(&a); close_result(&b); assert(!net_completions);
    upload("firmware",64); write_result=0;
    query(&a,"success"); close_result(&a);
    assert(writes==2 && net_completions==1);

    fresh(); upload("uboot",64); query(&a,"success");
    assert(kind==2);
    upload("factory",64); close_result(&a); assert(!net_completions);
    query(&b,"success"); assert(kind==3 && writes==2);
    close_result(&b); assert(net_completions==1);

    fresh(); upload("firmware",64); upload_id++; /* buffer overwritten */
    query(&a,"failed"); query(&b,"failed");
    close_result(&a); close_result(&b);
    assert(!writes && !net_completions);

    fresh(); upload("firmware",64); query(&a,"success");
    reset_upload_state(); close_result(&a);
    assert(!net_completions && !upgrade_success);

    fresh(); upload("firmware",0); query(&a,"failed"); close_result(&a);
    upload("unknown",64); query(&a,"failed"); close_result(&a);
    assert(!writes && !net_completions);

    fresh(); upload("initramfs",64); query(&a,"success");
    close_result(&a); assert(!writes && net_completions==1);
    assert(fw_type==FAILSAFE_FW_INITRAMFS); /* do_httpd will boot it */

    fresh(); upload("firmware",64); allocation_fail=1;
    query(&a,"busy"); assert(a.info.code==503 && !writes);
    close_result(&a); assert(!net_completions);
    allocation_fail=0; query(&a,"success"); close_result(&a);
    assert(writes==1 && net_completions==1);
    puts("PASS: cached success/failure, one write, upload generations, empty/invalid uploads, initramfs and allocation failure");
    return 0;
}
'''
    for marker, text in [('HTTPD_HEADER', str(ROOT/'include/net/httpd.h')),
                         ('GLOBALS', globals_), ('FW_ENUM', fw_enum),
                         ('UPLOAD_HANDLER', function(source, 'upload_handler')),
                         ('RESULT_HANDLER', function(source, 'result_handler'))]:
        code = code.replace(marker, text)
    with tempfile.TemporaryDirectory(prefix='failsafe-result-') as temp:
        path = Path(temp)
        (path/'linux').mkdir()
        (path/'linux/list.h').write_text('/* No list members in httpd public types. */\n')
        (path/'test.c').write_text(code)
        subprocess.run(['gcc','-std=gnu99','-Wall','-Werror','-I',str(path),
                        str(path/'test.c'),'-o',str(path/'test')],check=True)
        subprocess.run([str(path/'test')],check=True)


if __name__ == '__main__':
    main()
