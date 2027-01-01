package com.kaoyan.platform.ops;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;

class CsvExportControllerTest {
    @Test
    void neutralizesFormulaInjectionAndEscapesQuotes() {
        assertEquals("\"'=cmd|' /C calc'!A0\"", CsvExportController.csvCell("=cmd|' /C calc'!A0"));
        assertEquals("\"'+SUM(A1:A2)\"", CsvExportController.csvCell("+SUM(A1:A2)"));
        assertEquals("\"'  =1+1\"", CsvExportController.csvCell("  =1+1"));
        assertEquals("\"line1 line2\"", CsvExportController.csvCell("line1\nline2"));
        assertEquals("\"normal \"\"quoted\"\" text\"", CsvExportController.csvCell("normal \"quoted\" text"));
        assertEquals("\"\"", CsvExportController.csvCell(null));
    }
}
