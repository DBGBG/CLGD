package com.rizhao.esp.entity;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class ApiResponseTest {

    @Test
    void testSuccessResponse() {
        String data = \"test data\";
        ApiResponse<String> response = ApiResponse.success(data);

        assertEquals(0, response.getCode());
        assertEquals(\"success\", response.getMessage());
        assertEquals(data, response.getData());
    }

    @Test
    void testSuccessResponseWithCustomMessage() {
        String data = \"test data\";
        ApiResponse<String> response = ApiResponse.success(\"custom message\", data);

        assertEquals(0, response.getCode());
        assertEquals(\"custom message\", response.getMessage());
        assertEquals(data, response.getData());
    }

    @Test
    void testErrorResponse() {
        ApiResponse<String> response = ApiResponse.error(404, \"not found\");

        assertEquals(404, response.getCode());
        assertEquals(\"not found\", response.getMessage());
        assertNull(response.getData());
    }

    @Test
    void testErrorResponseDefaultCode() {
        ApiResponse<String> response = ApiResponse.error(\"server error\");

        assertEquals(500, response.getCode());
        assertEquals(\"server error\", response.getMessage());
        assertNull(response.getData());
    }

    @Test
    void testSetterAndGetter() {
        ApiResponse<Integer> response = new ApiResponse<>();
        response.setCode(200);
        response.setMessage(\"ok\");
        response.setData(42);

        assertEquals(200, response.getCode());
        assertEquals(\"ok\", response.getMessage());
        assertEquals(42, response.getData());
    }

    @Test
    void testToString() {
        ApiResponse<String> response = ApiResponse.success(\"test\");
        String str = response.toString();

        assertTrue(str.contains(\"0\"));
        assertTrue(str.contains(\"success\"));
    }
}
