package com.kaoyan.platform.config;

import org.junit.jupiter.api.Test;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.web.HttpMediaTypeNotSupportedException;
import org.springframework.web.HttpRequestMethodNotSupportedException;
import org.springframework.web.bind.MissingServletRequestParameterException;

import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Offline regression tests for F-R4-08 exception contract mappings.
 */
class HardeningRegressionTest {

    @Test
    void globalExceptionHandlerMaps400And405And415Cleanly() {
        GlobalExceptionHandler h = new GlobalExceptionHandler();
        MockHttpServletRequest req = new MockHttpServletRequest();

        var r400 = h.handleMissingOrBadParam(new MissingServletRequestParameterException("id", "long"), req);
        assertEquals(400, r400.getStatusCode().value());
        assertEquals("INVALID_ARGUMENT", r400.getBody().get("code"));

        var r405 = h.handleMethodNotAllowed(new HttpRequestMethodNotSupportedException("DELETE", List.of("GET")), req);
        assertEquals(405, r405.getStatusCode().value());
        assertEquals("METHOD_NOT_ALLOWED", r405.getBody().get("code"));

        var r415 = h.handleMediaType(new HttpMediaTypeNotSupportedException("text/plain"), req);
        assertEquals(415, r415.getStatusCode().value());
        assertEquals("UNSUPPORTED_MEDIA_TYPE", r415.getBody().get("code"));

        var rJson = h.handleUnreadable(null, req);
        assertEquals(400, rJson.getStatusCode().value());
        assertEquals("INVALID_ARGUMENT", rJson.getBody().get("code"));
    }
}
