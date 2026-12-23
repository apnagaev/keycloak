package biz.nagaev.keycloak.registration;

import java.util.HashSet;
import java.util.concurrent.atomic.AtomicInteger;
import jakarta.ws.rs.core.MultivaluedHashMap;
import org.keycloak.models.ModelException;

public class Checks {
    public static void main(String[] args) {
        var logins = new HashSet<String>();
        for (int i = 0; i < 10000; i++) {
            var name = TechnicalRegistration.randomLogin();
            assert name.matches("cl_[0-9a-f]{16}") && name.length() <= 20 && logins.add(name);
        }
        var attempt = new AtomicInteger();
        assert TechnicalRegistration.choose(() -> "v" + attempt.incrementAndGet(), "v1"::equals).equals("v2");
        try {
            TechnicalRegistration.choose(() -> "taken", x -> true);
            throw new AssertionError("exhausted candidates accepted");
        } catch (ModelException expected) { }
        var data = new MultivaluedHashMap<String,String>();
        data.add("email", "long.address.123456789@example.org");
        data.add("username", "other");
        data.add("username", "again");
        data.add("user.attributes.username", "override");
        TechnicalRegistration.setLogin(data, "cl_0123456789abcdef");
        assert data.size() == 2 && data.get("username").size() == 1;
        assert data.getFirst("username").equals("cl_0123456789abcdef");
        assert data.getFirst("email").equals("long.address.123456789@example.org");
        System.out.println("Technical login tests passed");
    }
}
