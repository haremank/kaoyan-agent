package com.kaoyan.platform.ops;

import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.security.access.prepost.PreAuthorize;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.servlet.mvc.method.annotation.StreamingResponseBody;

import java.io.BufferedWriter;
import java.io.OutputStreamWriter;
import java.nio.charset.StandardCharsets;

/**
 * Zero-bloat UTF-8 BOM streaming CSV export (replaces heavy EasyExcel/POI on small-heap JVM).
 * F-13 fix: trims leading whitespace before formula-injection check and neutralizes newlines.
 */
@RestController
public class CsvExportController {
    private final JdbcTemplate jdbc;

    public CsvExportController(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    @GetMapping("/api/admin/audit/export.csv")
    @PreAuthorize("hasRole('SUPER_ADMIN')")
    public ResponseEntity<StreamingResponseBody> exportAuditCsv() {
        StreamingResponseBody body = out -> {
            out.write(new byte[]{(byte) 0xEF, (byte) 0xBB, (byte) 0xBF});
            try (BufferedWriter w = new BufferedWriter(new OutputStreamWriter(out, StandardCharsets.UTF_8))) {
                w.write("id,actor,action,target,detail,created_at\n");
                jdbc.query("SELECT id, actor, action, target, detail, created_at FROM admin_audit ORDER BY id DESC LIMIT 10000",
                        rs -> {
                            try {
                                w.write(rs.getLong("id") + "," +
                                        csvCell(rs.getString("actor")) + "," +
                                        csvCell(rs.getString("action")) + "," +
                                        csvCell(rs.getString("target")) + "," +
                                        csvCell(rs.getString("detail")) + "," +
                                        csvCell(rs.getString("created_at")) + "\n");
                            } catch (Exception e) {
                                throw new RuntimeException(e);
                            }
                        });
                w.flush();
            }
        };
        return ResponseEntity.ok()
                .header(HttpHeaders.CONTENT_DISPOSITION, "attachment; filename=\"admin-audit.csv\"")
                .contentType(MediaType.parseMediaType("text/csv; charset=UTF-8"))
                .body(body);
    }

    static String csvCell(String raw) {
        if (raw == null) return "\"\"";
        String s = raw.replace('\r', ' ').replace('\n', ' ');
        String trimmedLeft = s.stripLeading();
        if (!trimmedLeft.isEmpty() && "=+-@\t".indexOf(trimmedLeft.charAt(0)) >= 0) {
            s = "'" + s;
        }
        return "\"" + s.replace("\"", "\"\"") + "\"";
    }
}
