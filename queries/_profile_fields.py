"""Shared identifier and name-search controls for the three profile reports."""

from html import escape


def profile_fields(form, action, example, *, union=False):
    def value(key, default=""):
        return escape(str(form.get(key) or default or ""), quote=True)

    file_number = ""
    if union:
        file_number = f"""
          <label>OLMS file number
            <input name="f_num" value="{value('f_num')}" placeholder="e.g. 123456">
          </label>"""
    ein = value("ein", "" if union else form.get("ein_list"))
    return f"""
    <div class="profile-fields">
      <div class="lookup">
        {file_number}
        <label>{"Matched IRS EIN" if union else "Known EIN"}
          <input id="ein" name="ein" value="{ein}" placeholder="e.g. 12-3456789">
        </label>
        <button type="submit">{escape(action)}</button>
      </div>
      <span class="alternative">or</span>
      <div class="lookup">
        <label>{"Organization name" if union else "Find EIN by organization name"}
          <input id="org_search" name="org_search" value="{value('org_search')}" placeholder="e.g. {escape(example)}">
        </label>
        <button class="secondary" type="submit" name="_action" value="search_org">Search Name</button>
      </div>
    </div>
    """
