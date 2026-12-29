/* Independent recovery-runtime test. It constructs a cycle only through the
 * private C boundary to audit the barrier; public scoped Thea cannot create it. */
#include "thea_runtime.c"
#include <assert.h>

int main(void) {
  TheaRegion outer, middle, inner;
  thea_region_begin(&outer);
  TheaValue initial[] = {thea_number(1), thea_number(0)};
  TheaValue storage = builtin_typed_storage_new(2, initial).value;
  thea_region_begin(&middle);
  TheaValue text = thea_string_from_bytes((const unsigned char *)"middle child", 12);
  TheaValue child = thea_list_from_values(1, &text);
  thea_region_begin(&inner);
  TheaValue cycle_initial = thea_number(0);
  TheaValue cycle = thea_list_from_values(1, &cycle_initial);
  cycle.as.list->as.values[0] = cycle;
  TheaValue fields[] = {child, cycle, child};
  TheaValue head = thea_list_from_values(3, fields);
  TheaValue write[] = {storage, thea_number(0), head};
  builtin_typed_storage_write(3, write);
  assert(thea_allocation(head.as.list)->region == &outer);
  assert(thea_allocation(child.as.list)->region == &outer);
  assert(thea_allocation(text.as.string)->region == &outer);
  assert(thea_allocation(cycle.as.list)->region == &outer);
  thea_region_end(&inner, thea_number(0));
  thea_region_end(&middle, thea_number(0));
  TheaValue saved = storage.as.list->as.values[0];
  TheaValue saved_child = saved.as.list->as.values[0];
  assert(saved_child.as.list->length == 1);
  assert(saved_child.as.list->as.values[0].as.string->length == 12);
  assert(saved.as.list->as.values[1].as.list->as.values[0].as.list == cycle.as.list);
  outer.collect_threshold = 0;
  thea_region_collect(1, &storage);
  size_t retained = outer.allocated_bytes;
  write[2] = thea_number(0);
  builtin_typed_storage_write(3, write);
  outer.collect_threshold = 0;
  thea_region_collect(1, &storage);
  assert(outer.allocated_bytes < retained);
  thea_region_end(&outer, thea_number(0));
  assert(thea_current_region == NULL);
  puts("typed C regions PASS: intermediate edges, shared graph, cycle, replacement");
  return 0;
}
