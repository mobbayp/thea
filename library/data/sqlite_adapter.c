/* The only callback in the SQLite package stays entirely inside C/SQLite.
 * Public ABI: https://www.sqlite.org/c3ref/set_authorizer.html
 * Action codes: https://www.sqlite.org/c3ref/c_alter_table.html
 * Opaque declarations also permit runtime-only SQLite installations. */
#include <stdint.h>
#include <stddef.h>

typedef struct sqlite3 sqlite3;
typedef int (*thea_sqlite_authorizer)(void *, int, const char *, const char *,
                                    const char *, const char *);
extern int sqlite3_set_authorizer(sqlite3 *, thea_sqlite_authorizer, void *);

static int thea_sqlite_deny_transaction(void *context, int action,
                                      const char *a, const char *b,
                                      const char *database, const char *trigger) {
    (void)context; (void)a; (void)b; (void)database; (void)trigger;
    /* SQLITE_TRANSACTION=22, SQLITE_SAVEPOINT=32, SQLITE_DENY=1. */
    return action == 22 || action == 32 ? 1 : 0;
}

int32_t thea_sqlite_transaction_guard(sqlite3 *database, int32_t enabled) {
    return sqlite3_set_authorizer(database,
        enabled ? thea_sqlite_deny_transaction : NULL, NULL);
}
