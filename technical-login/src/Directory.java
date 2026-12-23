package biz.nagaev.keycloak.registration;

import java.util.List;
import java.util.Locale;
import java.util.Map;
import javax.naming.NamingException;
import javax.naming.directory.BasicAttribute;
import javax.naming.directory.SearchControls;
import javax.naming.ldap.LdapName;
import javax.naming.ldap.Rdn;

import org.keycloak.authentication.FormContext;
import org.keycloak.models.LDAPConstants;
import org.keycloak.models.ModelException;
import org.keycloak.models.UserModel;
import org.keycloak.storage.UserStorageProvider;
import org.keycloak.storage.ldap.LDAPStorageProvider;
import org.keycloak.storage.ldap.idm.query.Condition;
import org.keycloak.storage.ldap.idm.query.internal.LDAPQueryConditionsBuilder;
import org.keycloak.storage.ldap.idm.store.ldap.LDAPOperationManager;

/** Only modify the new object's UPN and add its DN to the one configured group.
 * Uses Keycloak's LDAP connection settings, secret lookup and TLS trust store.
 */
final class Directory {
    private final String providerId, suffix;
    private final LdapName base, ou, group;
    private final LDAPOperationManager ldap;
    private final LDAPQueryConditionsBuilder filters = new LDAPQueryConditionsBuilder();

    static Directory open(FormContext ctx) throws NamingException {
        var config = ctx.getAuthenticatorConfig();
        require(config != null, "Missing technical registration settings");
        Map<String,String> opts = config.getConfig();
        var component = ctx.getRealm().getComponent(opts.get("ldapId"));
        require(component != null && "ldap".equals(component.getProviderId()) &&
                ctx.getRealm().getId().equals(component.getParentId()), "Wrong LDAP provider");
        var provider = (LDAPStorageProvider) ctx.getSession().getProvider(UserStorageProvider.class, component);
        require(provider != null && provider.getModel().isEnabled() && provider.synchronizeRegistrations()
                && provider.getModel().isImportEnabled(), "Expected an enabled writable registration provider");
        var cfg = provider.getLdapIdentityStore().getConfig();
        require(cfg.isActiveDirectory() && cfg.isObjectGUID() &&
                "sAMAccountName".equalsIgnoreCase(cfg.getUsernameLdapAttribute()) &&
                "cn".equalsIgnoreCase(cfg.getRdnLdapAttribute()), "Unexpected AD mapping");
        require(cfg.getConnectionUrl().toLowerCase(Locale.ROOT).startsWith("ldaps://"), "Requires LDAPS");
        var base = new LdapName(cfg.getUsersDn());
        var ou = new LdapName(cfg.getRelativeCreateDn() + cfg.getUsersDn());
        var group = new LdapName(opts.get("groupDn"));
        require(ou.equals(new LdapName(opts.get("creationDn"))) && ou.startsWith(base)
                && ou.size() > base.size() && "OU".equalsIgnoreCase(ou.getRdn(ou.size()-1).getType()),
                "Unexpected user creation OU");
        String filter = cfg.getCustomUserSearchFilter();
        require(group.startsWith(base) && filter != null && filter.toLowerCase(Locale.ROOT)
                .contains(("(memberOf=" + group + ")").toLowerCase(Locale.ROOT)), "Group outside the registration filter");
        String suffix = opts.get("suffix");
        require(suffix != null && suffix.matches("[A-Za-z0-9][A-Za-z0-9.-]{0,252}"), "Invalid UPN suffix");
        return new Directory(component.getId(), suffix, base, ou, group, new LDAPOperationManager(ctx.getSession(), cfg, null));
    }

    Directory(String id, String suffix, LdapName base, LdapName ou, LdapName group, LDAPOperationManager ldap) {
        this.providerId = id;
        this.suffix = suffix;
        this.base = base;
        this.ou = ou;
        this.group = group;
        this.ldap = ldap;
    }

    private static void require(boolean condition, String reason) {
        if (!condition) throw new ModelException(reason);
    }

    private boolean matches(LdapName dn, Condition filter) throws NamingException {
        return ldap.search(dn, filter, List.of("objectClass"), SearchControls.OBJECT_SCOPE).size() == 1;
    }

    void preflight(String login, String email) throws NamingException {
        require(email != null && !email.isBlank(), "Missing email");
        require(matches(group, filters.equal("objectClass", "group")), "Registration group missing");
        // Look outside the memberOf filter too. A previous incomplete registration must
        // never be adopted, joined to the group, or silently overwritten on retry.
        var existing = filters.orCondition(filters.equal("sAMAccountName", login),
                filters.equal("userPrincipalName", login + "@" + suffix), filters.equal("mail", email));
        require(ldap.search(base, existing, List.of("objectClass"), SearchControls.SUBTREE_SCOPE).isEmpty(),
                "Existing AD identity or email; check for partial registrations");
    }

    void finish(UserModel user, String login) throws NamingException {
        require(providerId.equals(user.getFederationLink()) && login.equals(user.getUsername()), "Unexpected registration target");
        LdapName dn = (LdapName) ou.clone();
        dn.add(new Rdn("cn", login));
        require(dn.equals(new LdapName(user.getFirstAttribute(LDAPConstants.LDAP_ENTRY_DN))), "Unexpected new user DN");
        String guid = user.getFirstAttribute(LDAPConstants.LDAP_ID);
        var found = ldap.search(dn, filters.equal("sAMAccountName", login),
                List.of("objectGUID", "userPrincipalName"), SearchControls.OBJECT_SCOPE);
        require(found.size() == 1, "New AD user not found");
        var attrs = found.get(0).getAttributes();
        require(guid != null && guid.equalsIgnoreCase(ldap.decodeEntryUUID(attrs.get("objectGUID").get())),
                "New user objectGUID mismatch");
        String upn = login + "@" + suffix;
        var current = attrs.get("userPrincipalName");
        if (current == null) ldap.addAttribute(dn, new BasicAttribute("userPrincipalName", upn));
        else require(upn.equalsIgnoreCase(current.get().toString()), "Conflicting UPN mapper");

        var membership = filters.equal("member", dn.toString());
        if (!matches(group, membership)) ldap.addAttribute(group, new BasicAttribute("member", dn.toString()));
        require(matches(group, membership), "Direct AD membership not confirmed");
    }
}
