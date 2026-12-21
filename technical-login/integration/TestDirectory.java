import com.unboundid.ldap.listener.*;
import com.unboundid.ldap.listener.interceptor.*;
import com.unboundid.ldap.sdk.*;
import com.unboundid.util.ssl.*;
import java.util.*;
import java.nio.file.*;
import java.net.*;
import java.nio.charset.StandardCharsets;

public class TestDirectory extends InMemoryOperationInterceptor {
    static InMemoryDirectoryServer server;
    static String base="dc=example,dc=org", group="cn=registration,ou=Groups,"+base;
    public void processAddRequest(InMemoryInterceptedAddRequest request) throws LDAPException {
        var add=request.getRequest().duplicate();
        if (add.hasAttribute("sAMAccountName")) {
            String name=add.getAttribute("sAMAccountName").getValue();
            if (name.length() > 20) throw new LDAPException(ResultCode.OTHER, "00000523 invalid account name");
            byte[] id = new byte[16]; new java.security.SecureRandom().nextBytes(id);
            add.addAttribute("objectGUID", id);
            add.addAttribute("objectCategory","user");
            request.setRequest(add); System.out.println("New test login "+name);
        }
    }
    public void processModifyRequest(InMemoryInterceptedModifyRequest request) throws LDAPException {
        var change=request.getRequest().duplicate();
        for (Modification mod:request.getRequest().getModifications()) {
            if (mod.getAttributeName().equalsIgnoreCase("member") && mod.getModificationType()==ModificationType.ADD) {
                for (String dn: mod.getValues()) {
                    server.modify(dn, new Modification(ModificationType.ADD,"memberOf",group));
                    System.out.println("Membership "+dn);
                }
            }
            if (mod.getAttributeName().equalsIgnoreCase("unicodePwd") && mod.getValueByteArrays().length>0) {
                String v=new String(mod.getValueByteArrays()[0],StandardCharsets.UTF_16LE);
                change.addModification(new Modification(ModificationType.REPLACE,"userPassword",v.substring(1,v.length()-1)));
            }
        }
        request.setRequest(change);
    }
    public static void main(String[] args) throws Exception {
        String secret=Files.readString(Path.of("secret")).trim();
        var config=new InMemoryDirectoryServerConfig(base);config.setSchema(null);
        // AD updates group member links when the Full Name mapper renames the user.
        config.setReferentialIntegrityAttributes("member");
        config.addAdditionalBindCredentials("CN=service,"+base,secret);
        config.addInMemoryOperationInterceptor(new TestDirectory());
        var ssl=new SSLUtil(new KeyStoreKeyManager("ldap.p12",secret.toCharArray(),"PKCS12",null),null);
        config.setListenerConfigs(InMemoryListenerConfig.createLDAPSConfig("ldaps",InetAddress.getByName("127.0.0.1"),16360,ssl.createSSLServerSocketFactory(),null));
        server=new InMemoryDirectoryServer(config); server.startListening();
        server.add("dn: "+base,"objectClass: domain","dc: example");
        for (String ou:List.of("Clients","Groups"))server.add("dn: ou="+ou+","+base,"objectClass: organizationalUnit","ou: "+ou);
        server.add("dn: "+group,"objectClass: group","cn: registration");
        System.out.println("Ready");
        while(true){
            Thread.sleep(1000);
            StringBuilder sb=new StringBuilder();
            for(var item:server.search(base,SearchScope.SUB,"(objectClass=*)","sAMAccountName","mail","userPrincipalName","member","memberOf").getSearchEntries())sb.append(item.toLDIFString());
            Files.writeString(Path.of("ldap-check.txt"),sb);
        }
    }
}
