<?php

require_once 'helper.php';

class db
{
    private string $host;
    private string $dbname;
    private int $port;
    private string $username;
    private string $password;
    private $link;
    private $result;

    public function __construct()
    {
        $db_conf = @parse_ini_file('/run/secrets/db_conf');
        if ($db_conf === false) {
            $this->fail('Legacy database configuration is unavailable');
        }
        $this->host = getenv('POSTGRES_HOST') ?: $db_conf['POSTGRES_HOST'];
        $this->dbname = $db_conf['POSTGRES_DB'];
        $this->port = $db_conf['POSTGRES_PORT'];
        $this->username = $db_conf['POSTGRES_USER'];
        $this->password = $db_conf['POSTGRES_PASSWORD'];

        $this->link = @pg_connect(
            "host={$this->host} port={$this->port} user={$this->username} password={$this->password} dbname={$this->dbname} options='--client_encoding=UTF8'",
        );

        if (!$this->link || pg_client_encoding($this->link) !== 'UTF8') {
            $this->fail('Could not connect to the legacy database with UTF-8');
        }
        $this->query("SET TIME ZONE 'UTC';");
    }

    private function fail(string $message): never
    {
        error_log($message);
        if (PHP_SAPI !== 'cli') {
            http_response_code(500);
            exit('Database error');
        }
        exit(1);
    }

    /**
     * @param string $sql
     * @param bool $ignore_error
     * @param array|null $params
     * @return resource|bool
     */
    public function query($sql, $ignore_error = false, ?array $params = null): mixed
    {
        $this->result = $params === null ? @pg_query($this->link, $sql) : @pg_query_params($this->link, $sql, $params);
        if (!$this->result && !$ignore_error) {
            $trace = debug_backtrace(DEBUG_BACKTRACE_IGNORE_ARGS, 2);
            $caller = end($trace);
            $this->fail('Legacy database query failed at ' . basename($caller['file']) . ":{$caller['line']}");
        }
        return $this->result;
    }

    /**
     * @param string $sql
     * @return array|false
     */
    public function getRow($sql): array|false
    {
        return pg_fetch_assoc($this->query($sql));
    }

    /**
     * @param string $sql
     * @return mixed
     */
    public function getValue($sql): mixed
    {
        $arr = pg_fetch_array($this->query($sql));
        return $arr[0];
    }

    /**
     * @param string $sql
     * @param array|null $params
     * @return array
     */
    public function getArray($sql, ?array $params = null): array
    {
        $arr = [];
        $this->result = $this->query($sql, false, $params);
        while ($this->result && ($x = pg_fetch_assoc($this->result))) {
            $arr[] = $x;
        }
        return $arr;
    }

    /**
     * @param string $table
     * @param string $fields
     * @param string $where
     * @return array
     */
    public function select($table, $fields = '*', $where = '1 = 1'): array
    {
        $sql = 'select ' . $fields . ' from ' . $table . " where $where";
        return $this->getArray($sql);
    }

    /**
     * @param string|null $data
     * @return string|null
     */
    public function escapeString($data): ?string
    {
        if ($data === null) {
            return null;
        }
        return pg_escape_string($this->link, $data);
    }

    /**
     * @param array $a
     * @return array
     */
    public function escapeArray($a): array
    {
        $res = [];
        foreach ($a as $k => $v) {
            $res[$k] = $this->escapeString($v);
        }
        return $res;
    }

    /**
     * @param string $table
     * @param string $fields
     * @param string|false $where
     * @return array|false
     */
    public function getFirstRow($table, $fields, $where = false): array|false
    {
        $sql = 'select ' . $fields . ' from ' . $table . '';
        if ($where) {
            $sql .= ' where ' . $where;
        }
        return $this->getRow($sql);
    }

    /**
     * @param string $table
     * @param string $fields
     * @param string $values
     * @return mixed
     */
    public function insert($table, $fields, $values): mixed
    {
        $sql = 'insert into ' . $table . '(' . $fields . ') values (' . $values . ')';
        return $this->query($sql);
    }

    /**
     * @param string $table
     * @param string $where
     * @return mixed
     */
    public function delete($table, $where): mixed
    {
        // Leave referenced rows and their dependents untouched.
        $sql = "DELETE FROM $table WHERE $where RETURNING *";
        // Keep the result object on failure so we can distinguish an FK violation from other DB errors.
        if (!pg_send_query($this->link, $sql)) {
            $this->fail('Could not send legacy cleanup query');
        }
        $result = pg_get_result($this->link);
        pg_get_result($this->link);
        if ($result && pg_result_status($result) === PGSQL_TUPLES_OK) {
            return $result;
        }
        if ($result && pg_result_error_field($result, PGSQL_DIAG_SQLSTATE) === '23503') {
            return false;
        }
        $this->fail('Legacy cleanup query failed');
    }

    /**
     * @param string $table
     * @param string $values
     * @param string $where
     * @return mixed
     */
    public function update($table, $values, $where = '1 = 1'): mixed
    {
        $sql = 'update ' . $table . ' set ' . $values . ' where ' . $where;
        return $this->query($sql);
    }

    /**
     * @return int
     */
    public function affected_rows(): int
    {
        return pg_affected_rows($this->result);
    }

    /**
     * @return void
     */
    public function close(): void
    {
        if ($this->link) {
            pg_close($this->link);
        }
    }

    public function __destruct()
    {
        $this->close();
    }
}
if (!defined('SKIP_DB_CONNECT')) {
    $db = new db();
}
