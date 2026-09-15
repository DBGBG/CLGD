package com.rizhao.esp.utils;

import com.rizhao.esp.entity.MeterLedger;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.*;

class CsvUtilsTest {

    @Test
    void testGroupByGdmc() {
        List<MeterLedger> list = Arrays.asList(
                new MeterLedger(1, \"LcRt1\", 133, \"1ESP1\"),
                new MeterLedger(2, \"LcRt2\", 134, \"1ESP1\"),
                new MeterLedger(3, \"LcRt3\", 135, \"1ESP2\"),
                new MeterLedger(4, \"LcRt4\", 136, \"ZS\")
        );

        Map<String, List<MeterLedger>> result = CsvUtils.groupByGdmc(list);

        assertEquals(3, result.size());
        assertTrue(result.containsKey(\"1ESP1\"));
        assertTrue(result.containsKey(\"1ESP2\"));
        assertTrue(result.containsKey(\"ZS\"));
        assertEquals(2, result.get(\"1ESP1\").size());
        assertEquals(1, result.get(\"1ESP2\").size());
        assertEquals(1, result.get(\"ZS\").size());
    }

    @Test
    void testGroupByGdmcEmptyList() {
        List<MeterLedger> list = new ArrayList<>();
        Map<String, List<MeterLedger>> result = CsvUtils.groupByGdmc(list);

        assertTrue(result.isEmpty());
    }

    @Test
    void testGroupByGdmcSingleItem() {
        List<MeterLedger> list = Arrays.asList(
                new MeterLedger(1, \"LcRt1\", 133, \"1ESP1\")
        );

        Map<String, List<MeterLedger>> result = CsvUtils.groupByGdmc(list);

        assertEquals(1, result.size());
        assertEquals(1, result.get(\"1ESP1\").get(0).getId());
        assertEquals(\"LcRt1\", result.get(\"1ESP1\").get(0).getInstanceName());
    }

    @Test
    void testReadCsvFileNotExists() {
        List<MeterLedger> result = CsvUtils.readCsv(\"nonexistent_file.csv\");
        assertNotNull(result);
        assertTrue(result.isEmpty());
    }
}
